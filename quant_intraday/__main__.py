"""Run NVDA research, shadow observation, and Alpaca Paper automation."""

import argparse
from pathlib import Path
import sqlite3
import sys

from quant_common.artifacts import publish_report
from quant_common.serde import InputError, canonical_json, iso_date, read_json, whole
from .alpaca import environment_transport, paper_status
from .capture import capture
from .data import Policy, assemble, load_manifest, timestamp
from .intake import download
from . import paper_cli
from .preflight import preflight
from .prospective import compare_prospective
from .replay import BASE, replay
from .study import evaluate, freeze, summarize


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('replay', 'freeze', 'evaluate'):
        command = commands.add_parser(name)
        command.add_argument('--manifest', type=Path, required=True)
        if name != 'replay':
            command.add_argument('--registry', type=Path, required=True)
        if name != 'freeze':
            command.add_argument('--output', type=Path, required=True)
        if name == 'evaluate':
            command.add_argument('--cohort', choices=('development', 'validation', 'sealed'), required=True)
    for name in ('download', 'capture'):
        command = commands.add_parser(name)
        command.add_argument('--output', type=Path, required=True)
        command.add_argument('--policy', type=Path, required=True)
        command.add_argument('--lot-shares', type=int, required=True)
        command.add_argument('--condition', action='append', required=True)
        if name == 'download':
            command.add_argument('--session', required=True)
        else:
            command.add_argument('--open', required=True)
            command.add_argument('--close', required=True)
    commands.add_parser('paper-status', help='Read-only flat/open-order check on Alpaca Paper')
    probe = commands.add_parser('preflight', help='Verify the Paper account, clock, and IEX subscription')
    probe.add_argument('--require-open-quote', action='store_true')
    probe.add_argument('--session', help='Require a specific exchange session (YYYY-MM-DD)')
    probe.add_argument('--lot-shares', type=int, default=1)
    probe.add_argument('--condition', action='append')
    probe.add_argument('--output', type=Path)
    assemble_command = commands.add_parser('assemble', help='Combine per-day historical manifests')
    assemble_command.add_argument('inputs', nargs='+', type=Path)
    assemble_command.add_argument('--output', required=True, type=Path)
    review = commands.add_parser('shadow-review', help='Compare 20 full IEX sessions with sealed history')
    review.add_argument('--sealed-report', required=True, type=Path)
    review.add_argument('--output', required=True, type=Path)
    review.add_argument('captures', nargs=20, type=Path)
    paper_cli.commands(commands)
    args = parser.parse_args(argv)
    try:
        if args.command == 'paper-run':
            paper_cli.run(args)
            return 0
        if args.command == 'paper-reconcile':
            paper_cli.reconcile(args)
            return 0
        if args.command == 'assemble':
            assemble(args.inputs, args.output)
            return 0
        if args.command == 'shadow-review':
            report = compare_prospective(args.captures, read_json(args.sealed_report))
            publish_report(args.output, canonical_json(report))
            return 0
        if args.command == 'paper-status':
            status = paper_status(environment_transport())
            print(canonical_json(status), end='')
            return 0 if status['flat_and_idle'] else 2
        if args.command == 'preflight':
            if args.output is not None and (args.output.exists() or args.output.is_symlink()
                                            or not args.output.parent.is_dir()):
                raise InputError('preflight report needs a new output in an existing directory')
            day = iso_date(args.session, 'expected session') if args.session is not None else None
            lot = whole(args.lot_shares, 'shares per quote unit')
            result = preflight(environment_transport(attempts=1, timeout=4),
                               require_quote=args.require_open_quote, expected_day=day,
                               lot=lot, allowed=frozenset(args.condition or ('R',)))
            content = canonical_json(result)
            if args.output is not None:
                publish_report(args.output, content)
            print(content, end='')
            return 0 if result['initial_account_flat_and_idle'] else 2
        if args.command in ('download', 'capture'):
            policy = read_json(args.policy)
            lot = whole(args.lot_shares, 'shares per quote lot')
            flags = frozenset(args.condition)
            if args.command == 'download':
                print(download(environment_transport(), args.session, policy, args.output, lot, flags))
                return 0
            opening, closing = timestamp(args.open), timestamp(args.close)
            if closing <= opening or not 3 * 3600 * 10**9 <= closing - opening <= 7 * 3600 * 10**9:
                raise InputError('invalid session interval')
            capture(args.output, opening, closing, Policy.parse(policy), lot, flags)
            return 0

        kind, policy, sessions, digest = load_manifest(args.manifest)
        outputs = [path.resolve() for path in (getattr(args, 'output', None),
                                               getattr(args, 'registry', None)) if path is not None]
        inputs = {args.manifest.resolve(), *(source.path for row in sessions for source in (row.iex, row.sip))}
        if len(set(outputs)) != len(outputs) or set(outputs) & inputs:
            raise InputError('report and registry must be distinct from each other and all inputs')
        if args.command == 'freeze':
            print(canonical_json(freeze(kind, sessions, digest, args.registry)), end='')
            return 0
        if args.output.exists() or args.output.is_symlink() or not args.output.parent.is_dir():
            raise InputError('output must be a new file with an existing parent directory')
        if args.command == 'evaluate':
            if not args.registry.is_file():
                raise InputError('freeze the experiment first')
            content = evaluate(kind, policy, sessions, digest, args.registry, args.cohort)
        else:
            if kind == 'historical' and len(sessions) == 120:
                raise InputError('evaluate the registered 120-session manifest by cohort')
            reports = replay(sessions, policy, BASE)
            content = canonical_json({'mode': 'offline_replay', 'kind': kind, 'symbol': 'NVDA',
                                      'manifest_sha256': digest,
                                      'summary': summarize(reports), 'days': reports})
        publish_report(args.output, content)
        return 0
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error) as error:
        print(f'NVDA workflow failed: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
