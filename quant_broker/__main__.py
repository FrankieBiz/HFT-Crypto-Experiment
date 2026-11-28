"""Read-only IBKR paper observation CLI (fake-transport rehearsal by default)."""

import argparse
import os
from pathlib import Path
import sys

from quant_core.serde import InputError, canonical_json, publish_report, source_identity
from .reconcile import run_capture_with_transport


class _SimulatedReadOnlyClient:
    """Offline fake IBKR transport exercising the full read-only callback contract."""

    def __init__(self):
        self.calls = []

    def connect(self, host, port, client_id):
        self.calls.append(('connect', host, port, client_id))

    def reqPositions(self):
        self.calls.append(('reqPositions',))

    def cancelPositions(self):
        self.calls.append(('cancelPositions',))

    def reqAccountSummary(self, req_id, group, tags):
        self.calls.append(('reqAccountSummary', req_id, group, tags))

    def cancelAccountSummary(self, req_id):
        self.calls.append(('cancelAccountSummary', req_id))

    def reqAllOpenOrders(self):
        self.calls.append(('reqAllOpenOrders',))

    def reqExecutions(self, req_id, filt):
        self.calls.append(('reqExecutions', req_id))

    def disconnect(self):
        self.calls.append(('disconnect',))


def _simulated_callbacks(collector):
    collector.on_next_valid_id(1, server_version=200)
    collector.on_managed_accounts('DU0000000')
    collector.on_position(
        account='DU0000000', con_id=756733, symbol='SPY', sec_type='STK',
        currency='USD', quantity='0', avg_cost='0', offset_ms=5,
    )
    collector.on_position_end()
    for tag, val, ccy in (
        ('AccountType', 'CASH', ''),
        ('NetLiquidation', '50000', 'USD'),
        ('TotalCashValue', '50000', 'USD'),
        ('SettledCash', '50000', 'USD'),
        ('AvailableFunds', '50000', 'USD'),
        ('ExcessLiquidity', '50000', 'USD'),
    ):
        collector.on_account_summary(
            req_id=collector.summary_req_id, account='DU0000000',
            tag=tag, value=val, currency=ccy, offset_ms=10,
        )
    collector.on_account_summary_end(collector.summary_req_id)
    collector.on_open_order_end()
    collector.on_exec_details_end(collector.exec_req_id)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read-only IBKR paper capture rehearsal (no orders).')
    commands = parser.add_subparsers(dest='command', required=True)
    sim = commands.add_parser('capture-sim', help='Offline fake-transport read-only capture rehearsal.')
    sim.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if os.path.lexists(args.output) or not args.output.parent.is_dir():
            raise InputError('output exists or parent directory missing')
        client = _SimulatedReadOnlyClient()
        report = run_capture_with_transport(
            client, paper_confirmed=True, read_only_confirmed=True, driver=_simulated_callbacks,
        )
        report['transport_scope'] = 'offline_simulated_client'
        report['code'] = source_identity(package='quant_broker')
        publish_report(args.output, canonical_json(report))
    except (InputError, OSError) as error:
        print(f'Broker capture error: {error}', file=sys.stderr)
        return 2
    print(f"Wrote read-only broker observation ({report['status']}): {args.output}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
