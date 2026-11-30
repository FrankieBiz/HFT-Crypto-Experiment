from contextlib import contextmanager
from datetime import date
import json
from unittest import TestCase
from unittest.mock import patch

from quant_common.serde import InputError
from quant_intraday.alpaca import TRADING_URL
from quant_intraday.data import format_time, timestamp
from quant_intraday.preflight import preflight

DAY = date(2026, 11, 30)
OPEN = timestamp('2026-11-30T14:30:00Z')
CLOSED = timestamp('2026-11-30T00:00:00Z')
DURING = timestamp('2026-11-30T14:31:00Z')


class Contract:
    def __init__(self, at, extra=(), orders=()):
        self.at, self.extra, self.orders = at, extra, orders
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        path = url.split('?')[0].removeprefix(TRADING_URL)
        responses = {
            '/v2/clock': {'timestamp': format_time(self.at), 'is_open': self.at > OPEN,
                          'next_open': '2026-11-30T09:30:00-05:00'},
            '/v2/calendar': [{'date': DAY.isoformat(), 'open': '09:30', 'close': '16:00'}],
            '/v2/assets/NVDA': {'status': 'active', 'symbol': 'NVDA', 'tradable': True},
            '/v2/account': {'id': 'private', 'cash': '1000', 'status': 'ACTIVE',
                            'trading_blocked': False, 'account_blocked': False},
            '/v2/positions': [],
            '/v2/orders': ([{'client_order_id': order} for order in self.orders]
                           if 'status=all' in url else []),
        }
        return json.dumps(responses[path]).encode()

    @contextmanager
    def connect(self):
        batches = iter([
            [{'T': 'success', 'msg': 'connected'}],
            [{'T': 'success', 'msg': 'authenticated'}],
            [{'T': 'subscription', 'quotes': ['NVDA'], 'statuses': ['NVDA']}],
            *self.extra,
        ])

        class Socket:
            def recv(self, timeout):
                batch = next(batches, None)
                if batch is None:
                    raise TimeoutError
                return json.dumps(batch)

            def send(self, _payload):
                pass

        yield Socket()

    def run(self, **kwargs):
        with patch.dict('os.environ', APCA_API_KEY_ID='fake', APCA_API_SECRET_KEY='fake'):
            return preflight(self.get, connect=self.connect, now=lambda: self.at, **kwargs)


def quote(time, bid=180.02, ask=180.03):
    return {'T': 'q', 'S': 'NVDA', 't': format_time(time), 'bp': bid, 'ap': ask,
            'bs': 100, 'as': 100, 'c': ['R']}


class PreflightTests(TestCase):
    def test_closed_preflight_authenticates_paper_and_iex_without_fabricating_quote(self):
        contract = Contract(CLOSED)
        report = contract.run(expected_day=DAY)
        self.assertEqual(report['session'], '2026-11-30')
        self.assertTrue(report['initial_account_flat_and_idle'])
        self.assertEqual(report['iex_subscription'], 'confirmed')
        self.assertEqual(report['open_quote']['status'], 'not_requested')
        self.assertNotIn('private', str(report))
        self.assertTrue(all(url.startswith(TRADING_URL + '/') for url in contract.calls))

    def test_open_preflight_checks_latest_quote_and_ignores_stale_quotes(self):
        contract = Contract(DURING, [
            [quote(DURING - 2_000_000_000)],
            [quote(DURING - 200_000_000), quote(DURING - 100_000_000, bid=180.03)],
            [quote(DURING - 50_000_000)],
        ])
        result = contract.run(require_quote=True, expected_day=DAY)
        self.assertEqual(result['open_quote']['age_ms'], 50)

    def test_wrong_date_closed_session_and_halt_fail_closed(self):
        with self.assertRaisesRegex(InputError, 'market must be open'):
            Contract(CLOSED).run(require_quote=True)
        with self.assertRaisesRegex(InputError, 'requested date'):
            Contract(CLOSED).run(expected_day=date(2026, 12, 1))
        with self.assertRaisesRegex(InputError, 'trading status'):
            Contract(DURING, [[quote(DURING), {'T': 's', 'S': 'NVDA', 'z': 'C', 'sc': 'H'}]]
                     ).run(require_quote=True)
        with self.assertRaisesRegex(InputError, 'no fresh'):
            Contract(DURING).run(require_quote=True)

    def test_paper_activity_is_reported_without_exposing_order_ids(self):
        report = Contract(CLOSED, orders=['private_order_id']).run()
        self.assertFalse(report['initial_account_flat_and_idle'])
        self.assertNotIn('private_order_id', str(report))
