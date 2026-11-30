from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal as D
import hashlib
import io
import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch
import urllib.error

from quant_common.artifacts import source_identity
from quant_common.serde import InputError, canonical_json
from quant_intraday.__main__ import main
from quant_intraday.broker import AlpacaPaper, Snapshot, terminal_fill
from quant_intraday.capture import observe
from quant_intraday.data import Policy, format_time, load_manifest, read_quotes, timestamp
from quant_intraday.paper import PaperSession, paper_journal
from quant_intraday.paper_cli import validate_evidence
from quant_intraday.strategy import Bars, Quote, SECOND, Setup, fresh
from quant_intraday.study import fingerprint, registry
from scripts.demo import synthetic_session


def receipt(row, *, status='filled', qty='1'):
    return {'client_order_id': row['client'], 'symbol': 'NVDA', 'side': row['side'],
            'qty': '1', 'type': 'limit', 'time_in_force': 'ioc', 'limit_price': row['price'],
            'status': status, 'filled_qty': qty, 'filled_avg_price': row['price'] if qty != '0' else None}


class FakeBroker:
    def __init__(self):
        self.pin = 'test-account'
        self.shares = 0
        self.orders = {}
        self.submissions = []
        self.lose_receipt = False
        self.fill_exit = True
        self.cash = D('1000')
        self.on_snapshot = lambda: None

    def account(self):
        return self.pin, self.cash

    def snapshot(self, _after):
        self.on_snapshot()
        return Snapshot(*self.account(), self.shares, frozenset(self.orders))

    def send(self, order):
        self.submissions.append(dict(order))
        if order['side'] == 'sell' and not self.fill_exit:
            result = receipt(order, status='canceled', qty='0')
        else:
            result = receipt(order)
            self.shares += 1 if order['side'] == 'buy' else -1
        self.orders[order['client']] = result
        if self.lose_receipt:
            raise TimeoutError('lost response')
        return result

    def lookup(self, client):
        return self.orders[client]


class PaperTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / 'paper.sqlite'
        self.halt = self.folder / 'HALT'
        self.opening = timestamp('2026-11-25T14:30:00Z')
        self.closing = timestamp('2026-11-25T21:00:00Z')
        self.clock = self.opening + 600 * SECOND
        self.broker = FakeBroker()
        self.policy = Policy(D(1000), D(250), D(10), D('.01'), D(0), D(0))
        self.setup = Setup(100, D('180.06'), D('180.25'), D('179.98'))

    def engine(self, db):
        return PaperSession(db, self.broker, '2026-11-25', self.opening, self.closing,
                            self.policy, self.halt, now=lambda: self.clock)

    def quote(self, bid='180.05', ask='180.06'):
        return Quote(self.clock, D(bid), D(ask), 100, 100)

    def test_insert_before_submit_then_stop_and_settled_cash(self):
        broker = self.broker
        with paper_journal(self.path) as db:
            engine = self.engine(db)
            engine.verify_account()

            def send(row):
                import sqlite3
                with closing(sqlite3.connect(self.path)) as independent:
                    self.assertEqual(independent.execute('SELECT status FROM orders WHERE client=?',
                                                         (row['client'],)).fetchone(), (None,))
                return FakeBroker.send(broker, row)

            broker.send = send
            engine.tick(self.clock, self.quote(), self.setup)
            self.assertEqual(broker.shares, 1)
            self.clock += SECOND
            engine.tick(self.clock, self.quote('179.97', '179.98'))
            engine.finish()
            self.assertEqual(broker.shares, 0)
            self.assertEqual(engine.bank(), (D('819.935'), D('-.120')))
            self.assertEqual([row['side'] for row in engine.rows()], ['buy', 'sell'])
            self.clock += 119 * SECOND
            engine.tick(self.clock, self.quote(), Setup(102, self.setup.limit, self.setup.target, self.setup.stop))
            self.assertEqual(len(broker.submissions), 2)

    def test_ambiguous_submit_restarts_as_recovery_only(self):
        self.broker.lose_receipt = True
        with paper_journal(self.path) as db:
            engine = self.engine(db)
            engine.verify_account()
            with self.assertRaisesRegex(InputError, 'reconciliation by client ID'):
                engine.tick(self.clock, self.quote(), self.setup)
            self.assertIsNotNone(engine.pending())
        self.broker.lose_receipt = False
        self.clock += SECOND
        with paper_journal(self.path) as db:
            engine = self.engine(db)
            engine.verify_account()
            self.assertTrue(engine.recovery_only)
            engine.tick(self.clock, self.quote(), self.setup)
            engine.finish()
            self.clock += 180 * SECOND
            engine.tick(self.clock, self.quote(), Setup(200, self.setup.limit, self.setup.target, self.setup.stop))
        self.assertEqual([row['side'] for row in self.broker.submissions], ['buy', 'sell'])

    def test_broker_mismatch_kill_file_and_stale_reconciliation_do_not_enter(self):
        with paper_journal(self.path) as db:
            engine = self.engine(db)
            engine.verify_account()
            self.halt.touch()
            engine.tick(self.clock, self.quote(), self.setup)
            self.halt.unlink()
            self.broker.on_snapshot = lambda: setattr(self, 'clock', self.clock + 2 * SECOND)
            engine.tick(self.clock, self.quote(), self.setup)
            self.assertEqual(self.broker.submissions, [])
            self.broker.on_snapshot = lambda: None
            self.broker.orders['manual-trade'] = {}
            with self.assertRaisesRegex(InputError, 'disagree'):
                engine.tick(self.clock, self.quote(), self.setup)
            self.assertEqual(self.broker.submissions, [])

    def test_exit_retries_cap_at_three_and_inventory_persists(self):
        with paper_journal(self.path) as db:
            engine = self.engine(db)
            engine.verify_account()
            engine.tick(self.clock, self.quote(), self.setup)
            self.broker.fill_exit = False
            self.halt.touch()
            for _ in range(3):
                self.clock += SECOND
                engine.tick(self.clock, self.quote())
            self.clock += SECOND
            with self.assertRaisesRegex(InputError, 'attempts exhausted'):
                engine.tick(self.clock, self.quote())
            with self.assertRaisesRegex(InputError, 'residual'):
                engine.finish()
            self.assertEqual(self.broker.shares, 1)
            self.assertEqual(len(self.broker.submissions), 4)

    def test_account_mismatch_cannot_resolve_prior_intent(self):
        with paper_journal(self.path) as db:
            engine = self.engine(db)
            engine.verify_account()
            self.broker.lose_receipt = True
            with self.assertRaises(InputError):
                engine.tick(self.clock, self.quote(), self.setup)
        self.broker.pin = 'another-account'
        with paper_journal(self.path) as db:
            engine = self.engine(db)
            with self.assertRaisesRegex(InputError, 'account changed'):
                engine.verify_account()
            self.assertIsNotNone(engine.pending())

    def test_ioc_that_never_goes_terminal_stops_without_resubmitting(self):
        def pending(row):
            self.broker.submissions.append(dict(row))
            response = receipt(row, status='pending_cancel', qty='0')
            self.broker.orders[row['client']] = response
            return response

        self.broker.send = pending
        with paper_journal(self.path) as db:
            engine = self.engine(db)
            engine.verify_account()
            engine.tick(self.clock, self.quote(), self.setup)
            self.clock += 8 * SECOND
            with self.assertRaisesRegex(InputError, 'still unresolved'):
                engine.tick(self.clock, self.quote(), self.setup)
            self.assertIsNotNone(engine.pending())
            self.assertEqual(len(self.broker.submissions), 1)

    def test_journal_allows_only_one_active_operator(self):
        with paper_journal(self.path):
            with self.assertRaisesRegex(InputError, 'another process'):
                with paper_journal(self.path):
                    self.fail('concurrent journal writer admitted')

    def test_broker_rejection_is_terminal_and_stops_entry_loop(self):
        def reject(row):
            self.broker.submissions.append(dict(row))
            response = receipt(row, status='rejected', qty='0')
            self.broker.orders[row['client']] = response
            return response

        self.broker.send = reject
        with paper_journal(self.path) as db:
            engine = self.engine(db)
            engine.verify_account()
            with self.assertRaisesRegex(InputError, 'broker rejected'):
                engine.tick(self.clock, self.quote(), self.setup)
            self.assertIsNone(engine.pending())
            self.assertEqual(engine.rows()[0]['status'], 'rejected')
            self.clock += 180 * SECOND
            with self.assertRaisesRegex(InputError, 'broker rejected'):
                engine.tick(self.clock, self.quote(), self.setup)
            self.assertEqual(len(self.broker.submissions), 1)

    def test_stream_strategy_drives_paper_entry_and_exit(self):
        _, _, [session], _ = load_manifest(synthetic_session(self.folder))
        self.clock = session.opening

        class Socket:
            handshake = iter([
                [{'T': 'success', 'msg': 'connected'}],
                [{'T': 'success', 'msg': 'authenticated'}],
                [{'T': 'subscription', 'quotes': ['NVDA'], 'statuses': ['NVDA']}],
            ])
            quotes = iter(read_quotes(session.iex, session.opening, session.closing))

            def send(self, _payload):
                pass

            def recv(socket, timeout):
                hello = next(socket.handshake, None)
                if hello:
                    return json.dumps(hello)
                quote = next(socket.quotes, None)
                if quote is None:
                    self.clock += int(timeout * SECOND)
                    raise TimeoutError
                self.clock = quote.time + SECOND // 2
                return json.dumps([{'S': 'NVDA', 'T': 'q', 't': format_time(quote.time),
                                    'bp': float(quote.bid), 'ap': float(quote.ask),
                                    'bs': quote.bid_size, 'as': quote.ask_size, 'c': ['R']}])

        self.closing = self.opening + 1800 * SECOND
        records = []
        with paper_journal(self.path) as db, patch.dict('os.environ', APCA_API_KEY_ID='fake',
                                                        APCA_API_SECRET_KEY='fake'):
            engine = self.engine(db)
            engine.verify_account()
            observe(Socket(), records.append, self.opening, self.closing, self.policy,
                    1, {'R'}, now=lambda: self.clock, on_tick=engine.tick)
            engine.finish()
        self.assertEqual([entry['side'] for entry in self.broker.submissions], ['buy', 'sell'])
        self.assertEqual([row['mode'] for row in records if row['event'] == 'signal'], ['paper'])

    def test_cli_checks_study_before_contacting_broker(self):
        args = ['paper-run', '--confirm-paper-orders', '--confirm-ioc-enabled',
                '--lot-shares', '1', '--condition', 'R']
        for flag in ('study-registry', 'study-manifest', 'shadow-review', 'journal', 'halt-file', 'output'):
            args += ['--' + flag, str(self.folder / flag)]
        with patch('quant_intraday.paper_cli.AlpacaPaper.from_environment') as connect:
            with patch('sys.stderr', new=io.StringIO()):
                self.assertEqual(main(args), 2)
            connect.assert_not_called()

    def test_evidence_requires_saved_sealed_result_and_20_matching_shadow_sessions(self):
        days = [date(2026, 1, 5) + timedelta(days=offset) for offset in range(220)]
        days = [day for day in days if day.weekday() < 5]
        source = {'path': 'quotes.csv', 'sha256': '0' * 64}
        sessions = []
        from datetime import datetime, timezone
        from quant_intraday.data import NY
        for day in days[:120]:
            opening = datetime.fromisoformat(f'{day}T09:30').replace(tzinfo=NY).astimezone(timezone.utc)
            closing_at = opening + timedelta(hours=6.5)
            sessions.append({'date': day.isoformat(), 'open': opening.strftime('%FT%TZ'),
                             'close': closing_at.strftime('%FT%TZ'), 'iex': source, 'sip': source})
        manifest = self.folder / 'study.json'
        raw = {'kind': 'historical', 'schema_version': 1, 'symbol': 'NVDA', 'sessions': sessions,
               'policy': json.loads(Path('examples/intraday/policy.json').read_text()),
               'provenance': "Alpaca historical IEX/SIP; lot shares=1; eligible conditions=['R']"}
        manifest.write_text(canonical_json(raw))
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        db_path, review_file = self.folder / 'study.sqlite', self.folder / 'review.json'
        sealed = {'cohort': 'sealed', 'manifest_sha256': digest,
                  'verdict': 'REVIEW_FOR_PROSPECTIVE_SHADOW',
                  'scenarios': {'base': {'summary': {'frequency_target_met': True}}}}
        with registry(db_path) as db:
            db.execute('INSERT INTO experiment VALUES (1, ?, ?)', (fingerprint(digest), canonical_json(sealed)))
        review = {'mode': 'prospective_observation', 'paper_candidate': True,
                  'strategy_source': source_identity(package='quant_intraday')['source_sha256'],
                  'policy': raw['policy'], 'lot_shares': 1, 'conditions': ['R'],
                  'sealed_manifest_sha256': digest, 'prospective_median_unique_signals': 6,
                  'maximum_session_p95_delay_ms': 400,
                  'sealed_report_sha256': hashlib.sha256(canonical_json(sealed).encode()).hexdigest(),
                  'sessions': [{'day': day.isoformat(), 'eligible_fraction': .9} for day in days[120:140]]}
        review_file.write_text(canonical_json(review))
        self.assertEqual(validate_evidence(manifest, db_path, review_file, 1, {'R'}), self.policy)
        review['sessions'][0]['eligible_fraction'] = .79
        review_file.write_text(canonical_json(review))
        with self.assertRaisesRegex(InputError, 'eligibility'):
            validate_evidence(manifest, db_path, review_file, 1, {'R'})

    def test_post_is_single_attempt_to_fixed_paper_host_even_on_rate_limit(self):
        with patch.dict('os.environ', APCA_API_KEY_ID='fake', APCA_API_SECRET_KEY='fake'):
            with patch('quant_intraday.broker._opener') as fake:
                request = fake.return_value.open
                request.side_effect = urllib.error.HTTPError('unused', 429, 'limited', None, None)
                broker = AlpacaPaper.from_environment()
                with self.assertRaisesRegex(InputError, 'HTTP 429'):
                    broker.send({'side': 'buy', 'price': '150.00', 'client': 'test'})
                request.assert_called_once()
                self.assertEqual(request.call_args.args[0].full_url, 'https://paper-api.alpaca.markets/v2/orders')
                self.assertEqual(request.call_args.args[0].get_method(), 'POST')

    def test_broker_payload_and_terminal_receipt_scope(self):
        sent = []
        order = {'side': 'buy', 'price': '150.00', 'client': 'test'}
        AlpacaPaper(None, sent.append).send(order)
        self.assertEqual(sent, [{'symbol': 'NVDA', 'qty': '1', 'side': 'buy', 'type': 'limit',
                                 'time_in_force': 'ioc', 'limit_price': '150.00',
                                 'client_order_id': 'test', 'extended_hours': False}])
        self.assertEqual(terminal_fill(order, receipt(order, status='canceled')), ('canceled', D('150.00')))
        self.assertIsNone(terminal_fill(order, receipt(order, status='pending_new', qty='0')))
        with self.assertRaisesRegex(InputError, 'fractional'):
            terminal_fill(order, receipt(order, status='partially_filled', qty='.5'))

    def test_transient_lock_keeps_bar_but_cannot_be_used_to_trade(self):
        bars = Bars()
        at = self.clock
        bars.observe(self.quote(), at)
        locked = self.quote('180.05', '180.05')
        bars.observe(locked, at)
        bars.close(at + 1)
        self.assertTrue(bars.history)
        self.assertFalse(fresh(bars.last, at + 1))
        bars.close(at + SECOND)
        self.assertFalse(bars.history)
