from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from quant_broker.capture import ReadOnlyTransportProxy
from quant_broker.reconcile import ReadOnlyCaptureCollector, run_capture_with_transport
from quant_research.serde import InputError, canonical_json

ROOT = Path(__file__).resolve().parents[1]
FIXED_NOW = lambda: datetime(2026, 10, 5, 14, 0, 0, tzinfo=timezone.utc)


class FakeBrokerClient:
    def connect(self, host, port, client_id): pass
    def reqPositions(self): pass
    def cancelPositions(self): pass
    def reqAccountSummary(self, req_id, group, tags): pass
    def cancelAccountSummary(self, req_id): pass
    def reqAllOpenOrders(self): pass
    def reqExecutions(self, req_id, filt): pass
    def disconnect(self): pass
    def placeOrder(self, *args): raise AssertionError('forbidden!')
    def cancelOrder(self, *args): raise AssertionError('forbidden!')


def _populate_clean(collector, account='DU99887766'):
    collector.on_next_valid_id(1, server_version=200)
    collector.on_managed_accounts(account)
    collector.on_position(account=account, con_id=756733, symbol='SPY', sec_type='STK',
                          currency='USD', quantity='10', avg_cost='500.00')
    collector.on_position_end()
    for tag, val in (('AccountType', 'CASH'), ('NetLiquidation', '50000'),
                     ('TotalCashValue', '45000'), ('SettledCash', '45000'),
                     ('AvailableFunds', '45000'), ('ExcessLiquidity', '45000')):
        collector.on_account_summary(req_id=collector.summary_req_id, account=account,
                                     tag=tag, value=val, currency='' if tag == 'AccountType' else 'USD')
    collector.on_account_summary_end(collector.summary_req_id)
    collector.on_open_order_end()
    collector.on_exec_details(req_id=collector.exec_req_id, account=account, exec_id='ex-1',
                              order_id=10, perm_id=100, client_id=91, con_id=756733, symbol='SPY',
                              sec_type='STK', currency='USD', side='BOT', shares='10',
                              price='500.00', broker_time_raw='20261005 09:31:00 US/Eastern')
    collector.on_exec_details_end(collector.exec_req_id)
    collector.on_commission_and_fees_report(exec_id='ex-1', commission='0.35', currency='USD')


class BrokerCaptureTests(unittest.TestCase):
    def test_allowlist_forbids_order_and_binding_methods_and_client_zero(self):
        proxy = ReadOnlyTransportProxy(FakeBrokerClient())
        for method in ('placeOrder', 'cancelOrder', 'reqGlobalCancel', 'reqAutoOpenOrders', 'reqIds'):
            with self.subTest(method=method), self.assertRaises(InputError):
                getattr(proxy, method)
        with self.assertRaises(InputError):
            ReadOnlyCaptureCollector(paper_confirmed=True, read_only_confirmed=True, client_id=0)
        with self.assertRaises(InputError):
            ReadOnlyCaptureCollector(paper_confirmed=False, read_only_confirmed=True)

    def test_privacy_aliasing_and_blocked_readiness_on_complete_capture(self):
        report = run_capture_with_transport(
            FakeBrokerClient(), paper_confirmed=True, read_only_confirmed=True,
            driver=_populate_clean, clock=FIXED_NOW,
        )
        dumped = canonical_json(report)
        self.assertNotIn('DU99887766', dumped)
        self.assertIn('PAPER_PRIMARY', dumped)
        self.assertEqual(report['status'], 'capture_complete')
        self.assertFalse(report['orders_enabled'])
        self.assertEqual(report['trading_readiness'], 'blocked')
        self.assertEqual(report['coherence'], 'not_certified')
        self.assertEqual(report['commission_coverage'], 'complete')

    def test_missing_commission_intervening_mutation_and_multi_account_block(self):
        def missing_comm(c):
            _populate_clean(c)
            c.commissions.clear()
        r1 = run_capture_with_transport(FakeBrokerClient(), paper_confirmed=True,
                                        read_only_confirmed=True, driver=missing_comm)
        self.assertEqual(r1['commission_coverage'], 'incomplete')
        self.assertIn('MISSING_COMMISSION_REPORT', r1['blockers'])

        def mutated_after_end(c):
            _populate_clean(c)
            c.on_position(account='DU99887766', con_id=756733, symbol='SPY', sec_type='STK',
                          currency='USD', quantity='12', avg_cost='500.00')
        r2 = run_capture_with_transport(FakeBrokerClient(), paper_confirmed=True,
                                        read_only_confirmed=True, driver=mutated_after_end)
        self.assertIn('POSITION_CHANGED_DURING_CAPTURE', r2['blockers'])

        def multi_acct(c):
            c.on_next_valid_id(1)
            c.on_managed_accounts('DU1,DU2')
        r3 = run_capture_with_transport(FakeBrokerClient(), paper_confirmed=True,
                                        read_only_confirmed=True, driver=multi_acct)
        self.assertEqual(r3['status'], 'blocked')

    def test_protobuf_commission_dedup_and_cli_sim(self):
        def dup_comm(c):
            _populate_clean(c)
            c.on_commission_and_fees_report(exec_id='ex-1', commission='0.35', currency='USD', via_protobuf=True)
        r = run_capture_with_transport(FakeBrokerClient(), paper_confirmed=True,
                                       read_only_confirmed=True, driver=dup_comm)
        self.assertEqual(len(r['commissions']), 1)

        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'capture.json'
            res = subprocess.run([sys.executable, '-m', 'quant_broker', 'capture-sim',
                                  '--output', str(out)], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(out.read_text())['trading_readiness'], 'blocked')


if __name__ == '__main__':
    unittest.main()
