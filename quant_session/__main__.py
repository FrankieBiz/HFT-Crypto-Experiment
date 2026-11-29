"""Shadow decision commands. No orders, broker connections or order methods exist here.

`plan` and `plan-portfolio` are offline. `live-inputs` is the only network use: it
reads the Alpaca calendar and SPY's free real-time IEX quote to render plan inputs.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys

from quant_core.serde import InputError, canonical_json, publish_report, source_identity
from quant_data.alpaca import NEW_YORK, environment_transport, fetch_calendar
from quant_data.bundle import read_bundle, read_universe_bundle
from quant_execution.almgren_chriss import slice_shadow_proposal
from quant_research.config import parse_adaptive_overlay, parse_config
from quant_research.portfolio import parse_portfolio_config
from .inputs import parse_schedule, parse_snapshot, read_document
from .ledger import DecisionLedger
from .live import build_schedule, build_snapshot, latest_quote, market_clock
from .paper_loop import run_closed_loop_paper_session
from .portfolio_planner import MultiAssetLedger, parse_portfolio_snapshot


def _now():
    return datetime.now(timezone.utc)


def live_inputs(args, transport=None):
    for target in (args.schedule_out, args.snapshot_out):
        if target.exists() or not target.parent.is_dir():
            raise InputError('live input outputs must be new files in existing directories')
    dataset = read_bundle(args.bundle)
    portfolio, _ = read_document(args.portfolio)
    get = transport or environment_transport()
    today = _now().astimezone(NEW_YORK).date()
    calendar = fetch_calendar(get, dataset.bars[0].session.isoformat(), today.isoformat())
    schedule = build_schedule(calendar, dataset.bars[0].session, today,
                              _now().replace(microsecond=0).isoformat())
    session = parse_schedule(schedule)['sessions'][-1]
    if not session['open_at'] <= _now() < session['close_at']:
        raise InputError(f"market is closed now; run between {session['open_at'].astimezone(NEW_YORK):%H:%M} "
                         f"and {session['close_at'].astimezone(NEW_YORK):%H:%M} New York time")
    quote = latest_quote(get)
    snapshot = build_snapshot(portfolio, quote, _now(), today)
    parse_snapshot(snapshot)
    publish_report(args.schedule_out, canonical_json(schedule))
    publish_report(args.snapshot_out, canonical_json(snapshot))
    print(f"Live inputs for {today}: IEX bid {quote['bid']} / ask {quote['ask']} at {quote['as_of']}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='Non-binding shadow session proposals; never places orders.')
    commands = parser.add_subparsers(dest='command', required=True)
    plan = commands.add_parser('plan')
    for field in ('bundle', 'config', 'schedule', 'snapshot', 'ledger', 'output'):
        plan.add_argument('--' + field, required=True, type=Path)
    plan.add_argument('--overlay', type=Path, help='Optional JSON adaptive overlay (band_bps, confirm_days, cadence, cash_yield_annual_bps).')
    plan.add_argument('--execution-plan', type=Path, help='Optional output file for Almgren-Chriss child slicing of any PROPOSED trade.')

    multi = commands.add_parser('plan-portfolio', help='Offline multi-asset portfolio shadow plan.')
    for field in ('universe', 'config', 'schedule', 'snapshot', 'ledger', 'output'):
        multi.add_argument('--' + field, required=True, type=Path)

    rehearse = commands.add_parser('paper-rehearse', help='Closed-loop offline paper OMS & broker reconciliation rehearsal.')
    rehearse.add_argument('--bundle', required=True, type=Path)
    rehearse.add_argument('--config', required=True, type=Path)
    rehearse.add_argument('--start-session', required=True)
    rehearse.add_argument('--end-session', required=True)
    rehearse.add_argument('--workdir', required=True, type=Path)
    rehearse.add_argument('--output', required=True, type=Path)
    rehearse.add_argument('--crash-session', help='Optional ISO date to simulate mid-order crash-restart recovery.')

    commands.add_parser('market-clock', help='Print "<open|closed|after> <seconds to run> <seconds to '
                        'next wake>" for today from the Alpaca calendar (used by scripts/run_daily.sh).')
    live = commands.add_parser('live-inputs', help='Render today\'s schedule and snapshot from the free '
                               'Alpaca calendar and IEX quote (keys from APCA_API_KEY_ID / APCA_API_SECRET_KEY).')
    for field in ('bundle', 'portfolio', 'schedule-out', 'snapshot-out'):
        live.add_argument('--' + field, required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'live-inputs':
            return live_inputs(args)
        if args.command == 'market-clock':
            now = _now()
            day = now.astimezone(NEW_YORK).date().isoformat()
            print(*market_clock(fetch_calendar(environment_transport(), day, day), now))
            return 0
        if args.command == 'plan-portfolio':
            inputs = (args.universe, args.config, args.schedule, args.snapshot)
            if args.ledger.resolve() in {p.resolve() for p in inputs}:
                raise InputError('ledger must differ from input paths')
            if args.output.resolve() in {p.resolve() for p in (*inputs, args.ledger)}:
                raise InputError('output must differ from input and ledger paths')
            universe = read_universe_bundle(args.universe)
            declarations, hashes = {}, {}
            for field in ('config', 'schedule', 'snapshot'):
                raw, content = read_document(getattr(args, field))
                declarations[field] = raw
                hashes[field] = hashlib.sha256(content).hexdigest()
            for package in ('quant_session', 'quant_research', 'quant_data'):
                hashes[package + '_source'] = source_identity(package=package)['source_sha256']
            pconfig = parse_portfolio_config(declarations['config'])
            content = MultiAssetLedger(args.ledger).plan(
                universe, pconfig, parse_schedule(declarations['schedule']),
                parse_portfolio_snapshot(declarations['snapshot'], pconfig), hashes,
            )
            report = json.loads(content)
            publish_report(args.output, content.decode('utf-8'))
            print(f"{report['status']}: {report['decision_id']}")
            return 0
        if args.command == 'paper-rehearse':
            from quant_core.serde import iso_date
            if os.path.lexists(args.output) or not args.output.parent.is_dir():
                raise InputError('output must be a fresh file in an existing directory')
            dataset = read_bundle(args.bundle)
            cfg_raw, _ = read_document(args.config)
            crash_day = iso_date(args.crash_session, 'crash_session') if args.crash_session else None
            report = run_closed_loop_paper_session(
                dataset,
                parse_config(cfg_raw),
                start_session=iso_date(args.start_session, 'start_session'),
                end_session=iso_date(args.end_session, 'end_session'),
                workdir=args.workdir,
                crash_on_session=crash_day,
            )
            publish_report(args.output, canonical_json(report))
            print(f"paper_rehearse: {report['reconciled_sessions']}/{report['sessions_evaluated']} reconciled (mismatches={report['mismatch_count']})")
            return 0

        inputs = (args.bundle, args.config, args.schedule, args.snapshot)
        if args.overlay is not None:
            inputs = (*inputs, args.overlay)
        if args.ledger.resolve() in {path.resolve() for path in inputs}:
            raise InputError('ledger must differ from input paths')
        if args.output.resolve() in {path.resolve() for path in (*inputs, args.ledger)}:
            raise InputError('output must differ from input and ledger paths')
        if args.execution_plan is not None and (
                os.path.lexists(args.execution_plan) or not args.execution_plan.parent.is_dir()
                or args.execution_plan.resolve() in {path.resolve() for path in (*inputs, args.ledger, args.output)}):
            raise InputError('execution-plan path must be fresh, distinct, and inside an existing directory')
        dataset = read_bundle(args.bundle)
        declarations = {}
        hashes = {}
        for field in ('config', 'schedule', 'snapshot'):
            raw, content = read_document(getattr(args, field))
            declarations[field] = raw
            hashes[field] = hashlib.sha256(content).hexdigest()
        overlay = None
        if args.overlay is not None:
            raw_ov, raw_ov_bytes = read_document(args.overlay)
            overlay = parse_adaptive_overlay(raw_ov)
            hashes['overlay'] = hashlib.sha256(raw_ov_bytes).hexdigest()
        for package in ('quant_session', 'quant_research', 'quant_data'):
            hashes[package + '_source'] = source_identity(package=package)['source_sha256']
        content = DecisionLedger(args.ledger).plan(
            dataset, parse_config(declarations['config']),
            parse_schedule(declarations['schedule']),
            parse_snapshot(declarations['snapshot']), hashes, overlay=overlay,
        )
        report = json.loads(content)
        publish_report(args.output, content.decode('utf-8'))
        if args.execution_plan is not None:
            if report['status'] == 'PROPOSED' and report['proposal'] is not None:
                prev_bars = [b for b in dataset.bars if b.session.isoformat() == report['signal_session']]
                daily_vol = prev_bars[-1].volume if prev_bars else dataset.bars[-1].volume
                slice_plan = slice_shadow_proposal(report['proposal'], daily_volume=daily_vol)
                slice_plan['decision_id'] = report['decision_id']
                publish_report(args.execution_plan, canonical_json(slice_plan))
            else:
                publish_report(args.execution_plan, canonical_json({
                    'schema_version': 1, 'scope': 'offline_shadow_slicing_guidance',
                    'decision_id': report['decision_id'], 'status': report['status'], 'primary': None,
                }))
        print(f"{report['status']}: {report['decision_id']}")
        return 0
    except (InputError, OSError) as error:
        print(f'input error: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
