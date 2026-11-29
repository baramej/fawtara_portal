# -*- coding: utf-8 -*-
import base64
import logging
from datetime import datetime

import requests
from lxml import etree
from markupsafe import Markup

from odoo import api, fields, models, Command
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

NS = {
    'cac': 'urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2',
    'cbc': 'urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2',
}

BUSINESS_STATUS = [
    ('NEW', 'New'),
    ('ACCEPTED', 'Accepted'),
    ('DISPUTED', 'Disputed'),
    ('REJECTED', 'Rejected'),
]
DELIVERY_STATUS = [
    ('RECEIVED', 'Received'),
    ('VALIDATED', 'Validated'),
    ('DELIVERING', 'Awaiting confirmation'),
    ('DELIVERED', 'Delivered'),
    ('REJECTED', 'Rejected (invalid)'),
]
REASON_CODES = [
    ('PRICE', 'Price differs from agreement'),
    ('QTY', 'Quantity differs'),
    ('NOT_ORDERED', 'Goods / services not ordered'),
    ('NOT_RECEIVED', 'Goods / services not received'),
    ('DUPLICATE', 'Duplicate invoice'),
    ('TAX', 'VAT incorrect'),
    ('REFERENCE', 'Missing / wrong PO or reference'),
    ('OTHER', 'Other'),
]
DECISION_PATH = {'ACCEPTED': 'accept', 'DISPUTED': 'dispute', 'REJECTED': 'reject'}


def _iso_dt(v):
    """'2026-11-29T10:01:02.123456' (UTC) → Odoo datetime string."""
    if not v:
        return False
    try:
        return fields.Datetime.to_string(datetime.fromisoformat(str(v).replace('Z', '')[:26]))
    except ValueError:
        return False


def _iso_date(v):
    try:
        return fields.Date.to_date(str(v)[:10]) if v else False
    except ValueError:
        return False


def _num(v):
    try:
        return float(v) if v not in (None, '') else 0.0
    except (TypeError, ValueError):
        return 0.0


def _sel(v, options):
    return v if v in dict(options) else False


class FawtaraReceivedInvoice(models.Model):
    _name = 'fawtara.received.invoice'
    _description = 'Received E-Invoice'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'received_at desc, id desc'

    _received_uuid_uniq = models.Constraint(
        'UNIQUE(received_uuid)', 'This received document already exists.')

    name = fields.Char(compute='_compute_name', store=True)
    received_uuid = fields.Char(required=True, readonly=True, index=True, copy=False)
    client_id = fields.Many2one('fawtara.client', readonly=True, index=True)
    company_id = fields.Many2one('res.company', readonly=True, index=True)
    environment = fields.Selection(
        [('PRODUCTION', 'Production'), ('SANDBOX', 'Sandbox')], default='PRODUCTION', readonly=True)

    # ── Document ──
    doc_kind = fields.Selection(
        [('INVOICE', 'Invoice'), ('CREDIT_NOTE', 'Credit Note')], readonly=True, default='INVOICE')
    self_billing = fields.Boolean(readonly=True)
    invoice_number = fields.Char(readonly=True, tracking=True)
    invoice_type_code = fields.Char(readonly=True)
    invoice_uuid_v5 = fields.Char(string='Invoice UUID', readonly=True)
    issue_date = fields.Date(readonly=True)
    due_date = fields.Date(readonly=True)
    buyer_reference = fields.Char(readonly=True)
    order_reference = fields.Char(string='PO Reference', readonly=True)
    billing_reference = fields.Char(string='Original Invoice', readonly=True,
                                    help='For credit notes: the invoice being credited')
    note = fields.Text(readonly=True)
    payment_account = fields.Char(string='Pay to (IBAN)', readonly=True)

    # ── Parties ──
    sender_participant = fields.Char(readonly=True)
    seller_name = fields.Char(string='Supplier', readonly=True)
    seller_vatin = fields.Char(string='Supplier VATIN', readonly=True)
    seller_email = fields.Char(string='Supplier Email', readonly=True)
    seller_address = fields.Char(string='Supplier Address', readonly=True)
    buyer_name = fields.Char(readonly=True)
    buyer_vatin = fields.Char(readonly=True)

    # ── Amounts ──
    currency_code = fields.Char(readonly=True)
    currency_id = fields.Many2one('res.currency', readonly=True)
    total_excl_tax = fields.Monetary(string='Untaxed', currency_field='currency_id', readonly=True)
    total_tax = fields.Monetary(string='VAT', currency_field='currency_id', readonly=True)
    total_incl_tax = fields.Monetary(string='Total', currency_field='currency_id', readonly=True)

    line_ids = fields.One2many('fawtara.received.invoice.line', 'invoice_id', readonly=True)
    line_count = fields.Integer(compute='_compute_line_count')

    # ── Delivery / compliance ──
    status = fields.Selection(DELIVERY_STATUS, readonly=True)
    delivery_channel = fields.Char(readonly=True)
    delivered_at = fields.Datetime(readonly=True)
    delivery_confirmed = fields.Boolean(readonly=True)
    delivery_ref = fields.Char(readonly=True)
    mls_code = fields.Char(string='MLS to Supplier', readonly=True)
    tax_status = fields.Char(string='Tax Reporting', readonly=True)
    received_at = fields.Datetime(readonly=True)
    sync_version = fields.Float(readonly=True, digits=(20, 0))

    # ── Business decision ──
    business_status = fields.Selection(BUSINESS_STATUS, default='NEW', readonly=True, tracking=True)
    business_reason_code = fields.Char(string='Reason', readonly=True)
    business_note = fields.Text(string='Decision Note', readonly=True)

    xml_attachment_id = fields.Many2one('ir.attachment', readonly=True, copy=False)
    pdf_attachment_id = fields.Many2one('ir.attachment', readonly=True, copy=False)

    @api.depends('invoice_number', 'seller_name')
    def _compute_name(self):
        for rec in self:
            rec.name = ' — '.join(filter(None, [rec.invoice_number, rec.seller_name])) or rec.received_uuid

    @api.depends('line_ids')
    def _compute_line_count(self):
        for rec in self:
            rec.line_count = len(rec.line_ids)

    # ══ Ingest (webhook + cron) ═══════════════════════════════════

    @api.model
    def upsert_from_fawtara(self, data):
        """data = {'document': {...summary...}, 'xmlBase64': optional}. Returns (record, created)."""
        doc = data.get('document') or {}
        uuid = doc.get('receivedUuid')
        if not uuid:
            raise ValueError('Missing document.receivedUuid')
        Model = self.sudo()
        rec = Model.search([('received_uuid', '=', uuid)], limit=1)
        incoming_version = _num(doc.get('syncVersion'))
        if rec and rec.sync_version and incoming_version and incoming_version < rec.sync_version:
            return rec, False   # stale push

        vals = self._vals_from_document(doc)
        client = self.env['fawtara.client']._resolve_from_fawtara(
            client_id=doc.get('clientId'), vatin=doc.get('buyerVatin'))
        if client:
            vals.update(client_id=client.id, company_id=client.company_id.id)

        created = not rec
        if rec:
            rec.write(vals)
        else:
            rec = Model.create(vals)

        if data.get('xmlBase64') and not rec.xml_attachment_id:
            rec._store_xml(base64.b64decode(data['xmlBase64']))

        if created:
            rec.message_post(body=Markup(
                '📥 Received %s <b>%s</b> from <b>%s</b> — %s %s<br/>'
                '<small>via Peppol, sender %s</small>') % (
                dict(self._fields['doc_kind'].selection).get(rec.doc_kind, ''),
                rec.invoice_number or '-', rec.seller_name or '-',
                rec.currency_code or '', f'{rec.total_incl_tax:,.3f}',
                rec.sender_participant or '-'))
        return rec, created

    @api.model
    def _vals_from_document(self, doc):
        code = doc.get('currencyCode')
        currency = self.env['res.currency'].with_context(active_test=False).search(
            [('name', '=', code)], limit=1) if code else self.env['res.currency']
        return {
            'received_uuid': doc.get('receivedUuid'),
            'environment': _sel(doc.get('environment'), [('PRODUCTION', ''), ('SANDBOX', '')]) or 'PRODUCTION',
            'doc_kind': _sel(doc.get('docKind'), [('INVOICE', ''), ('CREDIT_NOTE', '')]) or 'INVOICE',
            'self_billing': bool(doc.get('selfBilling')),
            'invoice_number': doc.get('invoiceNumber'),
            'invoice_type_code': doc.get('invoiceTypeCode'),
            'invoice_uuid_v5': doc.get('invoiceUuidV5'),
            'issue_date': _iso_date(doc.get('issueDate')),
            'currency_code': code,
            'currency_id': currency.id or False,
            'sender_participant': doc.get('senderParticipant'),
            'seller_vatin': doc.get('sellerVatin'),
            'seller_name': doc.get('sellerName'),
            'buyer_vatin': doc.get('buyerVatin'),
            'buyer_name': doc.get('buyerName'),
            'total_excl_tax': _num(doc.get('totalExclTax')),
            'total_tax': _num(doc.get('totalTax')),
            'total_incl_tax': _num(doc.get('totalInclTax')),
            'status': _sel(doc.get('status'), DELIVERY_STATUS),
            'delivery_channel': doc.get('deliveryChannel'),
            'delivered_at': _iso_dt(doc.get('deliveredAt')),
            'delivery_confirmed': bool(doc.get('deliveryConfirmed')),
            'delivery_ref': doc.get('deliveryRef'),
            'mls_code': doc.get('mlsCode'),
            'tax_status': doc.get('taxStatus'),
            'business_status': _sel(doc.get('businessStatus'), BUSINESS_STATUS) or 'NEW',
            'business_reason_code': doc.get('businessReasonCode'),
            'business_note': doc.get('businessNote'),
            'received_at': _iso_dt(doc.get('receivedAt')),
            'sync_version': _num(doc.get('syncVersion')),
        }

    def _store_xml(self, xml_bytes):
        self.ensure_one()
        att = self.env['ir.attachment'].sudo().create({
            'name': f'{self.invoice_number or self.received_uuid}.xml',
            'raw': xml_bytes,
            'mimetype': 'application/xml',
            'res_model': self._name,
            'res_id': self.id,
        })
        vals = {'xml_attachment_id': att.id}
        try:
            vals.update(self._vals_from_xml(xml_bytes))
        except Exception as e:  # noqa: BLE001 — summary data is still valid
            _logger.warning('Received %s — XML parse failed: %s', self.received_uuid, e)
        self.sudo().write(vals)

    @api.model
    def _vals_from_xml(self, xml_bytes):
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        root = etree.fromstring(xml_bytes, parser)

        def x(node, path):
            r = node.xpath(path, namespaces=NS)
            if not r:
                return False
            v = r[0] if isinstance(r[0], str) else r[0].text
            return (v or '').strip() or False

        supplier = './cac:AccountingSupplierParty/cac:Party'
        street = x(root, f'{supplier}/cac:PostalAddress/cbc:StreetName')
        city = x(root, f'{supplier}/cac:PostalAddress/cbc:CityName')
        vals = {
            'due_date': _iso_date(x(root, './cbc:DueDate') or x(root, './cac:PaymentMeans/cbc:PaymentDueDate')),
            'buyer_reference': x(root, './cbc:BuyerReference'),
            'order_reference': x(root, './cac:OrderReference/cbc:ID'),
            'billing_reference': x(root, './cac:BillingReference/cac:InvoiceDocumentReference/cbc:ID'),
            'note': '\n'.join(n.text.strip() for n in root.xpath('./cbc:Note', namespaces=NS) if n.text) or False,
            'payment_account': x(root, './cac:PaymentMeans/cac:PayeeFinancialAccount/cbc:ID'),
            'seller_email': x(root, f'{supplier}/cac:Contact/cbc:ElectronicMail'),
            'seller_address': ', '.join(filter(None, [street, city])) or False,
        }

        lines = [Command.clear()]
        for seq, ln in enumerate(root.xpath('./cac:InvoiceLine | ./cac:CreditNoteLine', namespaces=NS), start=1):
            qty_node = ln.xpath('./cbc:InvoicedQuantity | ./cbc:CreditedQuantity', namespaces=NS)
            net = _num(x(ln, './cbc:LineExtensionAmount'))
            rate = _num(x(ln, './cac:Item/cac:ClassifiedTaxCategory/cbc:Percent'))
            lines.append(Command.create({
                'sequence': seq,
                'line_ref': x(ln, './cbc:ID'),
                'name': x(ln, './cac:Item/cbc:Name') or 'Item',
                'description': x(ln, './cac:Item/cbc:Description'),
                'quantity': _num(qty_node[0].text) if qty_node else 0.0,
                'uom_code': qty_node[0].get('unitCode') if qty_node else False,
                'price_unit': _num(x(ln, './cac:Price/cbc:PriceAmount')),
                'net_amount': net,
                'vat_category': x(ln, './cac:Item/cac:ClassifiedTaxCategory/cbc:ID'),
                'vat_rate': rate,
                'vat_amount': round(net * rate / 100.0, 3),
            }))
        vals['line_ids'] = lines
        return vals

    # ══ Fawtara API ═══════════════════════════════════════════════

    @api.model
    def _target_for(self, client, environment):
        config = self.env['ir.config_parameter'].sudo()
        client = client.sudo()
        if environment == 'SANDBOX':
            return (config.get_param('fawtara.sandbox_url', 'http://localhost:8081').rstrip('/'),
                    client.sandbox_api_key)
        return (config.get_param('fawtara.api_url', 'http://localhost:8081').rstrip('/'),
                client.production_api_key)

    @api.model
    def _fawtara_call(self, client, environment, method, path, payload=None, raw=False):
        base, key = self._target_for(client, environment)
        if not key:
            raise UserError(f'No {environment.lower()} API key configured for {client.name}.')
        try:
            resp = requests.request(method, base + path, json=payload, timeout=30,
                                    headers={'X-API-Key': key, 'Accept': 'application/json'})
        except requests.RequestException as e:
            raise UserError(f'Cannot reach Fawtara: {e}') from e
        if resp.status_code >= 400:
            try:
                msg = resp.json().get('message') or resp.text
            except ValueError:
                msg = resp.text
            raise UserError(f'Fawtara {resp.status_code}: {msg}')
        if raw:
            return resp.content
        return resp.json() if resp.content else {}

    def _call(self, method, suffix='', payload=None, raw=False):
        self.ensure_one()
        if not self.client_id:
            raise UserError('This document is not linked to a Fawtara client.')
        return self._fawtara_call(self.client_id, self.environment, method,
                                  f'/api/v1/received/{self.received_uuid}{suffix}', payload, raw)

    # ══ Actions ═══════════════════════════════════════════════════

    def action_accept(self):
        self.ensure_one()
        self._decide('ACCEPTED')

    def action_dispute(self):
        return self._open_decision('DISPUTED')

    def action_reject(self):
        return self._open_decision('REJECTED')

    def _open_decision(self, decision):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': dict(BUSINESS_STATUS)[decision] + ' invoice',
            'res_model': 'fawtara.received.decision.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_invoice_id': self.id,
                'default_decision': decision,
                'default_seller_email': self.seller_email,
                'default_notify_seller': bool(self.seller_email),
            },
        }

    def _decide(self, decision, note=None, reason_code=None, notify_seller=False, seller_email=None):
        self.ensure_one()
        doc = self._call('POST', f'/{DECISION_PATH[decision]}',
                         {'note': note, 'reasonCode': reason_code, 'user': self.env.user.name})
        self.sudo().write(self._vals_from_document(doc))
        label = dict(BUSINESS_STATUS)[decision]
        reason = dict(REASON_CODES).get(reason_code, reason_code)
        self.message_post(body=Markup('<b>%s</b>%s%s') % (
            label,
            Markup(' — %s') % reason if reason else '',
            Markup('<br/>%s') % note if note else ''))
        if notify_seller:
            self._notify_seller(label, reason, note, seller_email)

    def _notify_seller(self, label, reason, note, seller_email=None):
        email = seller_email or self.seller_email
        if not email:
            self.message_post(body='Seller not notified — no supplier email on the invoice.')
            return
        template = self.env.ref('fawtara_portal.mail_template_received_decision')
        template.sudo().with_context(
            decision_label=label, reason_label=reason or '', decision_note=note or '',
        ).send_mail(self.id, force_send=True, email_values={'email_to': email})
        self.message_post(body=Markup('📧 Seller notified at <b>%s</b>') % email)

    def action_confirm_delivery(self):
        self.ensure_one()
        doc = self._call('POST', '/ack', {'ref': str(self.id)})
        self.sudo().write(self._vals_from_document(doc))
        self.message_post(body='Delivery confirmed to Fawtara.')

    def action_refresh(self):
        self.ensure_one()
        doc = self._call('GET')
        self.sudo().write(self._vals_from_document(doc))
        if not self.xml_attachment_id:
            self._store_xml(self._call('GET', '/xml', raw=True))

    def action_download_xml(self):
        self.ensure_one()
        if not self.xml_attachment_id:
            self._store_xml(self._call('GET', '/xml', raw=True))
        return {'type': 'ir.actions.act_url', 'target': 'self',
                'url': f'/web/content/{self.xml_attachment_id.id}?download=true'}

    def action_download_pdf(self):
        self.ensure_one()
        if not self.pdf_attachment_id:
            pdf = self._call('GET', '/pdf', raw=True)
            att = self.env['ir.attachment'].sudo().create({
                'name': f'{self.invoice_number or self.received_uuid}.pdf',
                'raw': pdf, 'mimetype': 'application/pdf',
                'res_model': self._name, 'res_id': self.id,
            })
            self.sudo().pdf_attachment_id = att
        return {'type': 'ir.actions.act_url', 'target': 'self',
                'url': f'/web/content/{self.pdf_attachment_id.id}?download=true'}

    # ══ Pull sync (cron + "Sync now") ═════════════════════════════

    @api.model
    def action_sync_now(self):
        client = self.env['fawtara.client']._get_current_client()
        if not client:
            raise UserError('Your company is not linked to a Fawtara client.')
        count = self._sync_client_all_envs(client, commit=False)
        return {'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'title': 'Received invoices', 'message': f'{count} document(s) synced',
                           'type': 'success', 'next': {'type': 'ir.actions.act_window_close'}}}

    @api.model
    def _cron_sync_received(self):
        for client in self.env['fawtara.client'].sudo().search([('company_id', '!=', False)]):
            try:
                self._sync_client_all_envs(client, commit=True)
            except Exception as e:  # noqa: BLE001
                self.env.cr.rollback()
                _logger.warning('Received sync failed for %s: %s', client.name, e)

    @api.model
    def _sync_client_all_envs(self, client, commit=False):
        total = 0
        client = client.sudo()
        for env_name, key_field, cursor_field in (
                ('PRODUCTION', 'production_api_key', 'received_cursor_production'),
                ('SANDBOX', 'sandbox_api_key', 'received_cursor_sandbox')):
            if not client[key_field]:
                continue
            total += self._sync_client(client, env_name, cursor_field)
            if commit:
                self.env.cr.commit()
        return total

    @api.model
    def _sync_client(self, client, env_name, cursor_field):
        cursor = client[cursor_field] or ''
        count = 0
        for _page in range(20):
            path = '/api/v1/received/changes?limit=100' + (f'&cursor={cursor}' if cursor else '')
            data = self._fawtara_call(client, env_name, 'GET', path)
            for item in data.get('items') or []:
                rec, _created = self.upsert_from_fawtara({'document': item})
                if not rec.xml_attachment_id:
                    rec._store_xml(self._fawtara_call(
                        client, env_name, 'GET', f'/api/v1/received/{rec.received_uuid}/xml', raw=True))
                if not item.get('deliveryConfirmed') and rec.company_id:
                    doc = self._fawtara_call(client, env_name, 'POST',
                                             f'/api/v1/received/{rec.received_uuid}/ack', {'ref': str(rec.id)})
                    rec.sudo().write(self._vals_from_document(doc))
                count += 1
            cursor = data.get('nextCursor') or cursor
            client.write({cursor_field: cursor})
            if not data.get('hasMore'):
                break
        return count


class FawtaraReceivedInvoiceLine(models.Model):
    _name = 'fawtara.received.invoice.line'
    _description = 'Received E-Invoice Line'
    _order = 'sequence, id'

    invoice_id = fields.Many2one('fawtara.received.invoice', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='invoice_id.company_id', store=True)
    currency_id = fields.Many2one(related='invoice_id.currency_id')
    sequence = fields.Integer()
    line_ref = fields.Char(string='#')
    name = fields.Char(string='Item')
    description = fields.Text()
    quantity = fields.Float(digits=(16, 3))
    uom_code = fields.Char(string='Unit')
    price_unit = fields.Float(string='Unit Price', digits=(16, 3))
    net_amount = fields.Monetary(string='Net', currency_field='currency_id')
    vat_category = fields.Char(string='VAT Cat.')
    vat_rate = fields.Float(string='VAT %')
    vat_amount = fields.Monetary(string='VAT', currency_field='currency_id')


class FawtaraClientReceived(models.Model):
    _inherit = 'fawtara.client'

    received_cursor_production = fields.Char(readonly=True, copy=False)
    received_cursor_sandbox = fields.Char(readonly=True, copy=False)