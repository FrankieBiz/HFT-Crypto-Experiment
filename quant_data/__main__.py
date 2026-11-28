"""Prepare/inspect declared local market-data files; fetch-alpaca is the only download."""

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import sys

from quant_core.serde import InputError, canonical_json, iso_date, publish_report
from .alpaca import FEEDS, environment_transport, fetch_inputs, fetch_universe, write_inputs
from .bundle import inspect_bundle, prepare_bundle, prepare_universe_bundle, read_universe_bundle


def main(argv=None):
    parser = argparse.ArgumentParser(description='Strict local data intake; downloads only via fetch-alpaca.')
    commands = parser.add_subparsers(dest='command', required=True)
    prepare = commands.add_parser('prepare', help='Normalize declared source exports into a research bundle.')
    for name in ('prices', 'distributions', 'calendar', 'metadata', 'output'):
        prepare.add_argument('--' + name, type=Path, required=True)
    prepare.add_argument('--allow-any-symbol', action='store_true')

    inspect = commands.add_parser('inspect', help='Validate bundle and export its coverage/provenance report.')
    inspect.add_argument('--bundle', type=Path, required=True)
    inspect.add_argument('--output', type=Path, required=True)
    inspect.add_argument('--allow-any-symbol', action='store_true')

    prep_multi = commands.add_parser('prepare-universe', help='Pack multiple symbol intake directories into an aligned .mqdata bundle.')
    prep_multi.add_argument('--input-dir', type=Path, action='append', required=True)
    prep_multi.add_argument('--output', type=Path, required=True)

    insp_multi = commands.add_parser('inspect-universe', help='Validate an aligned multi-asset .mqdata bundle.')
    insp_multi.add_argument('--bundle', type=Path, required=True)
    insp_multi.add_argument('--output', type=Path, required=True)

    fetch = commands.add_parser('fetch-alpaca', help='Download raw daily inputs from the free Alpaca API '
                                '(keys from APCA_API_KEY_ID / APCA_API_SECRET_KEY).')
    fetch.add_argument('--start', required=True, help='YYYY-MM-DD, first calendar date requested')
    fetch.add_argument('--end', required=True, help='YYYY-MM-DD, last completed session; must be before today (UTC)')
    fetch.add_argument('--symbol', default='SPY', help='Ticker symbol (default SPY)')
    fetch.add_argument('--symbols', help='Comma-separated tickers for multi-symbol fetch')
    fetch.add_argument('--feed', choices=sorted(FEEDS), default='iex',
                       help='Market data feed: iex (default, free) or sip (delayed consolidated)')
    fetch.add_argument('--output-dir', type=Path, required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == 'fetch-alpaca':
            start, end = iso_date(args.start, 'start'), iso_date(args.end, 'end')
            if end >= datetime.now(timezone.utc).date():
                raise InputError('end must be a completed session before today (UTC)')
            transport = environment_transport()
            if args.symbols:
                tickers = [item.strip() for item in args.symbols.split(',') if item.strip()]
                if os.path.lexists(args.output_dir) or not args.output_dir.parent.is_dir():
                    raise InputError('output directory exists or its parent is missing')
                fetched = fetch_universe(transport, tickers, start, end, feed=args.feed)
                args.output_dir.mkdir(mode=0o700)
                for sym, files in fetched.items():
                    write_inputs(args.output_dir / sym, files)
                print(f'Wrote Alpaca multi-asset intake ({args.feed.upper()}): {args.output_dir}; not for redistribution.')
                return 0
            files = fetch_inputs(transport, start, end, symbol=args.symbol, feed=args.feed)
            write_inputs(args.output_dir, files)
            print(f'Wrote Alpaca intake inputs ({args.symbol}, {args.feed.upper()}): {args.output_dir}; '
                  'not for redistribution. Next: quant_data prepare.')
            return 0
        if os.path.lexists(args.output) or not args.output.parent.is_dir():
            raise InputError('output exists or parent directory missing')
        if args.command == 'prepare':
            prepare_bundle(args.prices, args.distributions, args.calendar, args.metadata,
                           args.output, allow_any_symbol=args.allow_any_symbol)
        elif args.command == 'inspect':
            publish_report(args.output, canonical_json(
                inspect_bundle(args.bundle, allow_any_symbol=args.allow_any_symbol)))
        elif args.command == 'prepare-universe':
            prepare_universe_bundle(args.input_dir, args.output)
        else:
            universe = read_universe_bundle(args.bundle)
            publish_report(args.output, canonical_json(universe['metadata']))
    except (InputError, OSError) as error:
        print(f'intake error: {error}', file=sys.stderr)
        return 2
    print(f'Wrote offline {args.command} output: {args.output}; provenance is declared, not independently verified.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
