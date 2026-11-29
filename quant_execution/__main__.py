"""CLI for Almgren-Chriss execution planning and shortfall attribution."""

import argparse
import os
from pathlib import Path
import sys

from quant_core.serde import (InputError, canonical_json, decimal_value,
                              publish_report, read_json_document, source_identity, strict_keys, whole)
from .almgren_chriss import almgren_chriss_schedule, analyze_shortfall, calibrate_execution_model, parse_plan_config


def main(argv=None):
    parser = argparse.ArgumentParser(description='Offline optimal execution trajectory & shortfall attribution.')
    commands = parser.add_subparsers(dest='command', required=True)
    plan = commands.add_parser('plan', help='Compute Almgren-Chriss execution trajectory & frontier.')
    plan.add_argument('--config', required=True, type=Path)
    plan.add_argument('--output', required=True, type=Path)

    analyze = commands.add_parser('analyze', help='Attribute post-trade Implementation Shortfall vs arrival price.')
    analyze.add_argument('--input', required=True, type=Path)
    analyze.add_argument('--output', required=True, type=Path)

    calibrate = commands.add_parser('calibrate', help='Estimate empirical temporary impact eta from completed fills.')
    calibrate.add_argument('--input', required=True, type=Path)
    calibrate.add_argument('--output', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if os.path.lexists(args.output) or not args.output.parent.is_dir():
            raise InputError('output exists or parent directory missing')
        if args.command == 'plan':
            raw, _ = read_json_document(args.config)
            report = almgren_chriss_schedule(**parse_plan_config(raw))
        elif args.command == 'calibrate':
            raw, _ = read_json_document(args.input)
            strict_keys(raw, ('schema_version', 'daily_volatility', 'adv_shares', 'executed_orders'), 'calibration input')
            if type(raw['schema_version']) is not int or raw['schema_version'] != 1:
                raise InputError('unsupported calibration schema')
            report = calibrate_execution_model(
                raw['executed_orders'],
                daily_volatility=decimal_value(raw['daily_volatility'], 'daily_volatility', positive=True),
                adv_shares=whole(raw['adv_shares'], 'adv_shares', minimum=100),
            )
        else:
            raw, _ = read_json_document(args.input)
            strict_keys(raw, ('schema_version', 'side', 'arrival_price', 'decision_shares',
                              'fills', 'benchmark_close'), 'shortfall input')
            if type(raw['schema_version']) is not int or raw['schema_version'] != 1:
                raise InputError('unsupported shortfall schema')
            bench = decimal_value(raw['benchmark_close'], 'benchmark_close', positive=True) if raw['benchmark_close'] is not None else None
            report = analyze_shortfall(
                side=raw['side'],
                arrival_price=decimal_value(raw['arrival_price'], 'arrival_price', positive=True),
                decision_shares=whole(raw['decision_shares'], 'decision_shares'),
                fills=raw['fills'],
                benchmark_close=bench,
            )
        report['code'] = source_identity(package='quant_execution')
        publish_report(args.output, canonical_json(report))
    except (InputError, OSError) as error:
        print(f'Execution error: {error}', file=sys.stderr)
        return 2
    print(f'Wrote offline execution report: {args.output}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
