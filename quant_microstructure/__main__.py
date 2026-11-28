"""CLI for causal microstructure quote-flow evaluation and offline Alpaca quote intake."""

import argparse
import os
from pathlib import Path
import sys

from quant_core.serde import (InputError, canonical_json, decimal_value,
                              publish_report, read_json_document, source_identity, strict_keys, whole)
from .data import load_quote_events
from .evaluate import evaluate_six_models
from .features import ONE_SECOND_NS
from .intake import FEED_MAP, convert_alpaca_quotes


def main(argv=None):
    parser = argparse.ArgumentParser(description='Offline causal order-flow 6-model evaluation & quote intake.')
    commands = parser.add_subparsers(dest='command', required=True)

    ev = commands.add_parser('evaluate', help='Run G1/G2 6-candidate evaluation on a quote tape CSV.')
    ev.add_argument('--tape', required=True, type=Path)
    ev.add_argument('--config', required=True, type=Path)
    ev.add_argument('--output', required=True, type=Path)
    ev.add_argument('--open-sealed-test', action='store_true')

    conv = commands.add_parser('convert-alpaca-quotes', help='Convert exported Alpaca quotes JSON/JSONL to quote_tape.csv.')
    conv.add_argument('--input', required=True, type=Path)
    conv.add_argument('--output', required=True, type=Path)
    conv.add_argument('--symbol', default='SPY')
    conv.add_argument('--feed', choices=sorted(FEED_MAP), default='iex')

    args = parser.parse_args(argv)
    try:
        if os.path.lexists(args.output) or not args.output.parent.is_dir():
            raise InputError('output exists or parent missing')
        if args.command == 'convert-alpaca-quotes':
            summary = convert_alpaca_quotes(args.input, args.output, symbol=args.symbol, feed=args.feed)
            print(f"Converted {summary['rows']} quote events ({summary['feed_scope']}): {args.output}")
            return 0
        events, tape_sha = load_quote_events(args.tape)
        raw, _ = read_json_document(args.config)
        strict_keys(raw, ('schema_version', 'dev_sessions', 'val_sessions', 'test_sessions',
                          'quantity', 'initial_settled_cash', 'cost_per_share_round_trip',
                          'commission_per_order', 'uncertainty_buffer_per_share', 'max_participation',
                          'l_entry_ms', 'l_response_ms', 'l_exit_ms', 'feed_delay_ms', 'l2_penalty'),
                    'microstructure config')
        if type(raw['schema_version']) is not int or raw['schema_version'] != 1:
            raise InputError('unsupported microstructure config schema')
        params = {
            'quantity': whole(raw['quantity'], 'quantity'),
            'initial_settled_cash': decimal_value(raw['initial_settled_cash'], 'initial_settled_cash', positive=True),
            'cost_per_share_round_trip': decimal_value(raw['cost_per_share_round_trip'], 'cost_per_share_round_trip'),
            'commission_per_order': decimal_value(raw['commission_per_order'], 'commission_per_order'),
            'uncertainty_buffer_per_share': decimal_value(raw['uncertainty_buffer_per_share'], 'uncertainty_buffer_per_share'),
            'max_participation': decimal_value(raw['max_participation'], 'max_participation', positive=True),
            'l_entry_ns': whole(raw['l_entry_ms'], 'l_entry_ms', minimum=0) * 1_000_000,
            'l_response_ns': whole(raw['l_response_ms'], 'l_response_ms', minimum=0) * 1_000_000,
            'l_exit_ns': whole(raw['l_exit_ms'], 'l_exit_ms', minimum=0) * 1_000_000,
            'feed_delay_ns': whole(raw['feed_delay_ms'], 'feed_delay_ms', minimum=0) * 1_000_000,
            'max_quote_age_ns': 5 * ONE_SECOND_NS,
        }
        l2 = float(decimal_value(raw['l2_penalty'], 'l2_penalty'))
        report = evaluate_six_models(
            events,
            dev_sessions=tuple(raw['dev_sessions']),
            val_sessions=tuple(raw['val_sessions']),
            test_sessions=tuple(raw['test_sessions']),
            base_policy_params=params,
            l2_penalty=l2,
            open_sealed_test=args.open_sealed_test,
        )
        report['tape_sha256'] = tape_sha
        report['code'] = source_identity(package='quant_microstructure')
        publish_report(args.output, canonical_json(report))
    except (InputError, OSError) as error:
        print(f'Microstructure error: {error}', file=sys.stderr)
        return 2
    print(f"Wrote microstructure evaluation: {args.output}; selected={report['selected_candidate']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
