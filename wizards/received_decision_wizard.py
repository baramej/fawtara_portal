# -*- coding: utf-8 -*-
from odoo import fields, models
from odoo.exceptions import UserError

from ..models.fawtara_received_invoice import REASON_CODES


class FawtaraReceivedDecisionWizard(models.TransientModel):
    _name = 'fawtara.received.decision.wizard'
    _description = 'Dispute / Reject a received invoice'

    invoice_id = fields.Many2one('fawtara.received.invoice', required=True, readonly=True)
    decision = fields.Selection([('DISPUTED', 'Dispute'), ('REJECTED', 'Reject')], required=True, readonly=True)
    reason_code = fields.Selection(REASON_CODES, string='Reason', required=True)
    note = fields.Text(required=True, help='Shared with Fawtara and, if selected, emailed to the supplier.')
    notify_seller = fields.Boolean(string='Email the supplier')
    seller_email = fields.Char(string='Supplier email')

    def action_confirm(self):
        self.ensure_one()
        if self.notify_seller and not self.seller_email:
            raise UserError('Enter the supplier email or untick "Email the supplier".')
        self.invoice_id._decide(self.decision, note=self.note, reason_code=self.reason_code,
                                notify_seller=self.notify_seller, seller_email=self.seller_email)
        return {'type': 'ir.actions.act_window_close'}