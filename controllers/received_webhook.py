# -*- coding: utf-8 -*-
import hashlib
import hmac
import json
import logging
import time

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)
MAX_SKEW_SECONDS = 300


def _json(body, status=200):
    return request.make_response(json.dumps(body), status=status,
                                 headers={'Content-Type': 'application/json'})


def _verify(raw, header, secret):
    """X-Fawtara-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, t + '.' + body)>"""
    try:
        parts = dict(p.split('=', 1) for p in (header or '').split(',') if '=' in p)
        t = int(parts['t'])
        if abs(time.time() - t) > MAX_SKEW_SECONDS:
            return False
        expected = hmac.new(secret.encode(), f'{t}.'.encode() + raw, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, parts.get('v1', ''))
    except (KeyError, ValueError):
        return False


class FawtaraReceivedWebhook(http.Controller):

    @http.route('/fawtara/webhook/received', type='http', auth='none', methods=['POST'],
                csrf=False, save_session=False)
    def received(self, **kwargs):
        raw = request.httprequest.get_data()
        secret = request.env['ir.config_parameter'].sudo().get_param('fawtara.webhook_key') or ''
        if not secret or not _verify(raw, request.httprequest.headers.get('X-Fawtara-Signature'), secret):
            _logger.warning('Received-invoice webhook — invalid signature')
            return _json({'received': False, 'error': 'Invalid signature'}, 401)

        event = request.httprequest.headers.get('X-Fawtara-Event', '')
        try:
            data = json.loads(raw)
            if event == 'ping' or data.get('event') == 'ping':
                return _json({'received': True, 'ref': 'ping'})

            rec, created = request.env['fawtara.received.invoice'].sudo().upsert_from_fawtara(data)
            _logger.info('Received-invoice webhook — %s %s (%s, created=%s)',
                         event, rec.received_uuid, rec.company_id.name or 'NO COMPANY', created)
            if not rec.company_id:
                # 2xx without confirmation → Fawtara sends MLS AB; document stays pullable
                return _json({'received': False, 'error': 'Buyer is not mapped to an Odoo company'})
            return _json({'received': True, 'ref': str(rec.id)})

        except json.JSONDecodeError:
            request.env.cr.rollback()
            return _json({'received': False, 'error': 'Invalid JSON'}, 400)
        except Exception as e:  # noqa: BLE001
            request.env.cr.rollback()
            _logger.error('Received-invoice webhook error: %s', e, exc_info=True)
            return _json({'received': False, 'error': str(e)}, 500)