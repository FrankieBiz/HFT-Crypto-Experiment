"""Command-line local research replay. Nothing here connects to a broker."""

import argparse
import hashlib
import os
import sys
from dataclasses import asdict
from pathlib import Path

from quant_core.serde import (InputError, canonical_json, iso_date,
                              publish_report, read_json_document, source_identity)
from . import __version__
from .backtest import run_research
from .config import parse_adaptive_overlay, parse_config
from .data import load_dataset
from .evaluation import parse_protocol, evaluate_registered, freeze_selection, release_holdout
from .experiments import ExperimentRegistry
from .portfolio import parse_portfolio_config, run_multi_asset_research
from .robustness import cpcv_evaluate, walk_forward_diagnostics
from .strategy import calendar_period_ends

ASSUMPTIONS = [
    'Exploratory offline simulation; no strategy profitability or readiness is established.',
    'Raw unadjusted daily SPY prices; no splits; declared dividend coverage and calendar supplied by input owner.',
    'Completed-close signals trade only at following-session open; last-close target remains unexecuted.',
    'Causal dividend-aware SMA; whole shares; long-only cash funding; no daily rebalance.',
    'Buy-and-hold uses same start, capital, costs, sizing and risk; it retries entry until admissible.',
    'Open marks, post-fill open marks and closing marks update drawdown; buy halt is latched; sells still require admission.',
    'Dividends accrue before ex-date trading; receivables enter NAV; cash is credited before first supplied session on/after pay date.',
    'Entry sizing uses prior-close NAV and price, reduced at open for limits, fees and prior-volume capacity.',
    'Full exits exceeding order/capacity limits are rejected and reported; no forced or assumed partial liquidation.',
    'Flat adverse spread/slippage/impact and configurable fee scenarios are assumptions, not calibrated broker/exchange execution.',
    'One fill per admitted transition; no queue modeling; no cash interest, taxes, settlement delays or fractional shares.',
    'ETF expenses are already reflected in raw market prices; no separate expense-ratio deduction.',
    'Replay is exploratory; chronological evaluation and frozen holdout release use separate commands.',
    'Input hash/coverage checks do not independently verify market data, corporate-action completeness or exchange calendar accuracy.',
    'Positions can drift beyond entry exposure cap; end holdings and unpaid receivables remain marked.',
]


def _load_research_dataset(args):
    if args.bundle is not None:
        if args.data is not None or args.manifest is not None:
            raise InputError('use --bundle or --data plus --manifest, never both')
        from quant_data.bundle import read_bundle
        return read_bundle(args.bundle)
    if args.data is None or args.manifest is None:
        raise InputError('supply --bundle or both --data and --manifest')
    return load_dataset(args.data, args.manifest)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Offline ETF trend research using local input files.')
    subparsers = parser.add_subparsers(dest='command', required=True)
    replay = subparsers.add_parser('replay', help='Compare daily trend with buy-and-hold under cost stress.')
    replay.add_argument('--data', type=Path)
    replay.add_argument('--manifest', type=Path)
    replay.add_argument('--bundle', type=Path)
    replay.add_argument('--config', required=True, type=Path)
    replay.add_argument('--overlay', type=Path)
    replay.add_argument('--evaluation-start', help='YYYY-MM-DD; default first session after lookback warmup')
    replay.add_argument('--output', required=True, type=Path)

    for command in ('evaluate', 'holdout'):
        operation = subparsers.add_parser(command, help='Offline chronological ' + command)
        for field in ('data', 'manifest', 'bundle'):
            operation.add_argument('--' + field, type=Path)
        for field in ('config', 'protocol', 'registry', 'selection', 'output'):
            operation.add_argument('--' + field, required=True, type=Path)
        operation.add_argument('--overlay', type=Path)
        operation.add_argument('--run-id', required=True)

    recovery = subparsers.add_parser('recover', help='Export a stored completed result without recomputation.')
    recovery.add_argument('--registry', required=True, type=Path)
    recovery.add_argument('--run-id', required=True)
    recovery.add_argument('--output', required=True, type=Path)

    robust = subparsers.add_parser('robustness', help='Expanding walk-forward and paired bootstrap diagnostics (pre-holdout).')
    for field in ('data', 'manifest', 'bundle'):
        robust.add_argument('--' + field, type=Path)
    for field in ('config', 'protocol', 'output'):
        robust.add_argument('--' + field, required=True, type=Path)
    robust.add_argument('--train-min', type=int, default=252)
    robust.add_argument('--step', type=int, default=63)
    robust.add_argument('--block-size', type=int, default=20)
    robust.add_argument('--samples', type=int, default=500)

    cpcv = subparsers.add_parser('cpcv', help='Combinatorial Purged Cross-Validation + PSR/DSR/PBO (pre-holdout).')
    for field in ('data', 'manifest', 'bundle'):
        cpcv.add_argument('--' + field, type=Path)
    for field in ('config', 'protocol', 'output'):
        cpcv.add_argument('--' + field, required=True, type=Path)
    cpcv.add_argument('--groups', type=int, default=6)
    cpcv.add_argument('--k-test', type=int, default=2)
    cpcv.add_argument('--purge', type=int, default=2)

    port = subparsers.add_parser('portfolio', help='Multi-asset diversified trend portfolio simulation (.mqdata).')
    port.add_argument('--universe', required=True, type=Path)
    port.add_argument('--config', required=True, type=Path)
    port.add_argument('--evaluation-start')
    port.add_argument('--output', required=True, type=Path)

    args = parser.parse_args(argv)
    try:
        targets = [args.output]
        if args.command == 'evaluate':
            targets.append(args.selection)
        if len(set(path.resolve() for path in targets)) != len(targets):
            raise InputError('outputs must have distinct paths')
        if args.command in ('evaluate', 'holdout') and any(target.resolve() == args.registry.resolve() for target in targets):
            raise InputError('report/selection outputs must differ from registry')
        if args.command == 'holdout' and not args.registry.is_file():
            raise InputError('holdout requires existing experiment registry')
        for target in targets:
            if os.path.lexists(target) or not target.parent.is_dir():
                raise InputError('output already exists or parent directory is missing')
        if args.command == 'recover':
            if not args.registry.is_file():
                raise InputError('existing registry required for recovery')
            with ExperimentRegistry(args.registry) as registry:
                report = registry.result(args.run_id)
            publish_report(args.output, canonical_json(report))
            print(f'Recovered stored report: {args.output}')
            return 0
        if args.command == 'portfolio':
            from quant_data.bundle import read_universe_bundle
            universe = read_universe_bundle(args.universe)
            raw_config, config_bytes = read_json_document(args.config)
            pconfig = parse_portfolio_config(raw_config)
            warmup = max(pconfig.lookback, pconfig.vol_lookback)
            sessions = universe['sessions']
            if len(sessions) <= warmup:
                raise InputError('universe dataset has no evaluation sessions after warmup')
            start = iso_date(args.evaluation_start, 'evaluation start') if args.evaluation_start else sessions[warmup]
            report = run_multi_asset_research(universe, pconfig, start)
            report.update({
                'code': source_identity(version=__version__),
                'config': asdict(pconfig),
                'config_sha256': hashlib.sha256(config_bytes).hexdigest(),
                'universe_metadata': universe['metadata'],
            })
            publish_report(args.output, canonical_json(report))
            print(f'Wrote offline multi-asset research report: {args.output}')
            return 0

        dataset = _load_research_dataset(args)
        raw_config, config_bytes = read_json_document(args.config)
        config = parse_config(raw_config)
        overlay = parse_adaptive_overlay(read_json_document(args.overlay)[0]) if getattr(args, 'overlay', None) is not None else None
        if len(dataset.bars) <= config.lookback:
            raise InputError('dataset has no evaluation sessions after warmup')
        if args.command == 'replay':
            start = iso_date(args.evaluation_start, 'evaluation start') if args.evaluation_start else dataset.bars[config.lookback].session
            extra = {}
            if overlay is not None:
                p_ends = calendar_period_ends([b.session for b in dataset.bars], overlay.cadence) if overlay.cadence != 'daily' else None
                extra = {'band_bps': overlay.band_bps, 'confirm_days': overlay.confirm_days,
                         'cadence': overlay.cadence, 'period_ends': p_ends,
                         'cash_yield_annual_bps': overlay.cash_yield_annual_bps}
            report = run_research(dataset, config, start, **extra)
            report.update({
                'schema_version': 1, 'code': source_identity(version=__version__), 'config': asdict(config),
                'config_sha256': hashlib.sha256(config_bytes).hexdigest(),
                'data_sha256': dataset.data_sha256, 'manifest_sha256': dataset.manifest_sha256,
                'provenance': dataset.manifest, 'assumptions': ASSUMPTIONS,
            })
            if overlay is not None:
                report['overlay'] = asdict(overlay)
        elif args.command in ('robustness', 'cpcv'):
            protocol = parse_protocol(read_json_document(args.protocol)[0], dataset)
            code = source_identity(version=__version__)['source_sha256']
            if args.command == 'robustness':
                report = walk_forward_diagnostics(
                    dataset, config, protocol, code,
                    train_min_sessions=args.train_min, step_sessions=args.step,
                    block_size=args.block_size, bootstrap_samples=args.samples,
                )
            else:
                report = cpcv_evaluate(
                    dataset, config, protocol, code,
                    n_groups=args.groups, k_test=args.k_test, purge_sessions=args.purge,
                )
        else:
            protocol = parse_protocol(read_json_document(args.protocol)[0], dataset)
            code = source_identity(version=__version__)['source_sha256']
            with ExperimentRegistry(args.registry) as registry:
                if args.command == 'evaluate':
                    report = evaluate_registered(dataset, config, protocol, code, registry=registry, run_id=args.run_id, overlay=overlay)
                    artifact = freeze_selection(dataset, config, protocol, code, report, overlay=overlay)
                    registry.register_freeze(args.run_id, artifact)
                    publish_report(args.selection, canonical_json(artifact))
                else:
                    artifact = read_json_document(args.selection)[0]
                    report = release_holdout(artifact, dataset, config, protocol, code, registry=registry, run_id=args.run_id, overlay=overlay)
        publish_report(args.output, canonical_json(report))
    except InputError as error:
        print(f'input error: {error}', file=sys.stderr)
        return 2
    except Exception as error:
        print(f'runtime error: {error}', file=sys.stderr)
        return 1
    print(f'Wrote offline research report: {args.output} ({dataset.manifest["kind"]} data; strategy unproven)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
