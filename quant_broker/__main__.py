"""Read-only IBKR paper observation CLI (fake-transport rehearsal, opt-in isolated Paper check, and book reconciliation)."""

import argparse
import contextlib
from decimal import Decimal
import os
from pathlib import Path
import sys

from quant_core.serde import InputError, canonical_json, decimal_value, publish_report, read_json_document, source_identity
from .paper_gateway import capture_paper_isolated, run_paper_capture_session, validate_paper_target
from .reconcile import reconcile_shadow_against_broker, run_capture_with_transport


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
    parser = argparse.ArgumentParser(description='Read-only IBKR paper capture & reconciliation (never places orders).')
    commands = parser.add_subparsers(dest='command', required=True)

    sim = commands.add_parser('capture-sim', help='Offline fake-transport read-only capture rehearsal.')
    sim.add_argument('--output', required=True, type=Path)

    paper = commands.add_parser('capture-paper', help='Opt-in subprocess-isolated read-only Paper Gateway snapshot.')
    paper.add_argument('--host', default='127.0.0.1')
    paper.add_argument('--port', type=int, default=4002)
    paper.add_argument('--client-id', type=int, default=91)
    paper.add_argument('--timeout', type=float, default=15.0)
    paper.add_argument('--confirm-paper', action='store_true', required=True)
    paper.add_argument('--confirm-read-only', action='store_true', required=True)
    paper.add_argument('--output', type=Path)
    paper.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)

    rec = commands.add_parser('reconcile', help='Compare declared shadow portfolio against captured read-only broker snapshot.')
    rec.add_argument('--portfolio', required=True, type=Path)
    rec.add_argument('--snapshot', required=True, type=Path)
    rec.add_argument('--symbol', default='SPY')
    rec.add_argument('--tolerance', default='0.01')
    rec.add_argument('--output', required=True, type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == 'capture-paper':
            cfg = validate_paper_target(
                host=args.host, port=args.port, client_id=args.client_id, timeout=args.timeout,
                paper_confirmed=args.confirm_paper, read_only_confirmed=args.confirm_read_only,
            )
            if args.worker:
                with open(os.devnull, 'w') as sink:
                    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                        report = run_paper_capture_session(cfg)
                sys.stdout.write(canonical_json(report))
                return 0 if report.get('status') in ('capture_complete', 'capture_incomplete') else 2
            report = capture_paper_isolated(cfg)
            report['code'] = source_identity(package='quant_broker')
            if args.output is not None:
                if os.path.lexists(args.output) or not args.output.parent.is_dir():
                    raise InputError('output exists or parent directory missing')
                publish_report(args.output, canonical_json(report))
            else:
                print(canonical_json(report), end='')
            return 0 if report.get('status') in ('capture_complete', 'capture_incomplete') else 2

        if os.path.lexists(args.output) or not args.output.parent.is_dir():
            raise InputError('output exists or parent directory missing')

        if args.command == 'reconcile':
            shadow, _ = read_json_document(args.portfolio)
            snap, _ = read_json_document(args.snapshot)
            report = reconcile_shadow_against_broker(
                shadow, snap, symbol=args.symbol, tolerance=decimal_value(args.tolerance, 'tolerance'),
            )
            report['code'] = source_identity(package='quant_broker')
            publish_report(args.output, canonical_json(report))
            print(f"Wrote offline broker-shadow reconciliation (matched={report['matched']}): {args.output}")
            return 0 if report['matched'] else 2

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
