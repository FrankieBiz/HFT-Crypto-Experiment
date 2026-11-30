from dataclasses import replace
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from quant_common.serde import InputError
from quant_intraday.alpaca import paper_status
from quant_intraday.capture import observe
from quant_intraday.data import assemble, load_manifest, read_quotes, timestamp
from quant_intraday.intake import download
from quant_intraday.prospective import review_capture
from quant_intraday.replay import BASE, matched_times, replay
from quant_intraday.strategy import BAR, Bars, Quote
from quant_intraday.study import evaluate, freeze
from scripts.demo import synthetic_session


class IntradayTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def simulate(self, **options):
        _, policy, sessions, _ = load_manifest(synthetic_session(self.folder, **options))
        return replay(sessions, policy, BASE)[0]

    def test_delayed_entry_and_target_at_bid(self):
        day = self.simulate()
        entry, exit_order = day['orders']
        self.assertEqual(day['round_trips'], 1)
        self.assertEqual(entry['fill'], Decimal('180.06'))
        self.assertEqual(timestamp(entry['arrival']) - timestamp(entry['submitted']), 500_000_000)
        self.assertEqual(timestamp(entry['reported']) - timestamp(entry['arrival']), 500_000_000)
        self.assertEqual(exit_order['reason'], 'target')
        self.assertEqual(day['net_pnl'], Decimal('0.140'))
        self.assertEqual(day['cash_spendable_at_close'], Decimal('819.935'))

    def test_entry_limit_blocks_chasing(self):
        day = self.simulate(bad_entry=True)
        self.assertEqual(day['round_trips'], 0)
        self.assertEqual(day['orders'][0]['status'], 'unfilled')
        self.assertEqual(len(day['orders']), 1)

    def test_stop_timeout_and_stale_exit(self):
        for reason in ('stop', 'timeout', 'stale'):
            with self.subTest(reason=reason):
                day = self.simulate(exit_pattern=reason)
                if reason == 'stale':
                    self.assertTrue(day['recovery_latched'])
                    self.assertTrue(day['unresolved_exposure'])
                    self.assertIsNone(day['net_pnl'])
                else:
                    entry, exit_order = day['orders']
                    self.assertEqual(day['round_trips'], 1)
                    self.assertEqual(exit_order['reason'], reason)
                    if reason == 'timeout':
                        self.assertEqual(timestamp(exit_order['submitted']) - timestamp(entry['reported']),
                                         180_000_000_000)

    def test_later_quotes_cannot_change_initial_entry(self):
        normal = self.simulate()['orders'][0]
        adverse = self.simulate(exit_pattern='stop')['orders'][0]
        self.assertEqual(normal, adverse)

    def test_risk_and_modified_quote_file_fail_closed(self):
        _, policy, sessions, _ = load_manifest(synthetic_session(self.folder))
        limited = replace(policy, max_notional=Decimal('50'))
        day = replay(sessions, limited, BASE)[0]
        self.assertEqual(day['orders'], [])
        self.assertEqual(day['risk_rejections'], 1)
        with (self.folder / 'sip.csv').open('a') as handle:
            handle.write('\n')
        with self.assertRaisesRegex(InputError, 'digest mismatch'):
            replay(sessions, policy, BASE)

    def test_bad_quote_resets_warmed_bar_state(self):
        bars = Bars()
        for index in range(1, 29):
            at = BAR * index
            bars.observe(Quote(at - 1, Decimal('10'), Decimal('10.01'), 100, 100), at - 1)
            bars.close(at)
        self.assertEqual(len(bars.history), 27)
        at = BAR * 29
        bars.observe(Quote(at - 2, Decimal('0'), Decimal('0'), 0, 0), at - 2)
        bars.observe(Quote(at - 1, Decimal('10'), Decimal('10.01'), 100, 100), at - 1)
        bars.close(at)
        self.assertEqual(len(bars.history), 0)

    def test_historical_download_paginates_converts_and_assembles(self):
        calls = []
        policy = json.loads(Path('examples/intraday/policy.json').read_text())

        def get(url):
            calls.append(url)
            if '/v2/calendar' in url:
                return b'[{"date":"2024-01-02","open":"09:30","close":"16:00"}]'
            page = {'quotes': {'NVDA': [{'t': '2024-01-02T14:30:00.000000001Z'
                                        if 'page_token=' not in url else '2024-01-02T14:30:01Z',
                                        'bp': 100, 'ap': 101, 'bs': 2, 'as': 1, 'c': ['R']}]}}
            page['next_page_token'] = None if 'page_token=' in url else 'next'
            return json.dumps(page).encode()

        path = download(get, '2024-01-02', policy, self.folder / 'day', 100, {'R'})
        self.assertEqual(len(calls), 5)
        combined = self.folder / 'manifest.json'
        assemble([path], combined)
        kind, _, [session], _ = load_manifest(combined)
        self.assertEqual(kind, 'historical')
        content = session.iex.path.read_bytes()
        quote = next(read_quotes(session.iex, session.opening, session.closing))
        self.assertEqual((quote.bid, quote.ask, quote.bid_size, quote.ask_size), (100, 101, 200, 100))
        self.assertEqual(session.iex.digest, hashlib.sha256(content).hexdigest())

    def test_study_does_not_accept_synthetic_or_changed_manifest(self):
        kind, policy, [session], digest = load_manifest(synthetic_session(self.folder))
        database = self.folder / 'study.sqlite'
        with self.assertRaisesRegex(InputError, '120 historical'):
            freeze(kind, [session] * 120, digest, database)
        sessions = [replace(session, day='2026-11-24')] * 120
        freeze('historical', sessions, digest, database)
        with self.assertRaisesRegex(InputError, 'exact manifest'):
            evaluate('historical', policy, sessions, 'changed', database, 'sealed')

    def test_paper_snapshot_only_reads_the_hard_coded_paper_host(self):
        calls = []

        def get(url):
            self.assertTrue(url.startswith('https://paper-api.alpaca.markets/'))
            calls.append(url)
            return (b'{"status":"ACTIVE","trading_blocked":false,"id":"private"}'
                    if '/account?' in url else b'[]')

        report = paper_status(get)
        self.assertEqual(len(calls), 3)
        self.assertTrue(report['flat_and_idle'])
        self.assertNotIn('private', str(report))

    def test_time_matched_control_uses_same_session_bin_and_geometry(self):
        _, policy, sessions, _ = load_manifest(synthetic_session(self.folder))
        day = replay(sessions, policy, BASE)[0]
        entries = matched_times(sessions[0], day)
        (at, distances), = entries.items()
        self.assertTrue(600_000_000_000 <= at - sessions[0].opening < 1_800_000_000_000)
        self.assertEqual(distances, (Decimal('0.13'), Decimal('0.09')))
        self.assertEqual(entries, matched_times(sessions[0], day))

    def test_capture_authenticates_then_records_status_and_stops(self):
        _, policy, [session], _ = load_manifest(synthetic_session(self.folder))
        opening = session.opening
        packets = iter([
            [{'T': 'success', 'msg': 'connected'}],
            [{'T': 'success', 'msg': 'authenticated'}],
            [{'T': 'subscription', 'quotes': ['NVDA'], 'statuses': ['NVDA']}],
            [{'T': 's', 'S': 'NVDA', 'sc': 'H'}],
        ])

        class Socket:
            def recv(self, timeout):
                return json.dumps(next(packets))

            def send(self, message):
                sent.append(json.loads(message)['action'])

        marks = iter([opening, opening + 100])
        sent, records = [], []
        with patch.dict(os.environ, APCA_API_KEY_ID='dummy', APCA_API_SECRET_KEY='dummy'):
            with self.assertRaisesRegex(InputError, 'trading status'):
                observe(Socket(), records.append, opening, session.closing, policy, 100, {'R'},
                        now=lambda: next(marks))
        self.assertEqual(sent, ['auth', 'subscribe'])
        self.assertEqual([row['event'] for row in records], ['status'])

    def test_capture_audit_uses_receipt_delay_and_requires_full_footer(self):
        path = self.folder / 'capture.jsonl'
        rows = [
            {'event': 'start', 'symbol': 'NVDA', 'feed': 'iex',
             'open': '2026-11-25T14:30:00Z', 'close': '2026-11-25T21:00:00Z'},
            {'event': 'quote', 'received': '2026-11-25T14:39:59.987Z',
             'data': {'t': '2026-11-25T14:39:59.512Z'}},
            {'event': 'signal', 'at': '2026-11-25T14:40:00Z', 'mode': 'shadow'},
        ]
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        with self.assertRaisesRegex(InputError, 'complete-session footer'):
            review_capture(path)
        with path.open('a') as handle:
            handle.write('{"event":"complete","full_session":true,"quotes":1}\n')
        reviewed = review_capture(path)
        self.assertEqual((reviewed.day, reviewed.quotes, reviewed.signals, reviewed.delay_p95_ms),
                         ('2026-11-25', 1, 1, 475))
        self.assertGreater(reviewed.valid_bar_fraction, 0)
