"""Run the NVDA replay and generic control checks on invented data."""

import argparse
import csv
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quant_intraday.data import COLUMNS, format_time, timestamp
from quant_intraday.strategy import SECOND
from scripts.build import build


def synthetic_session(folder, *, exit_pattern='target', bad_entry=False):
    opening = '2026-11-25T14:30:00Z'
    start = timestamp(opening)
    paths = {}
    for feed in ('iex', 'sip'):
        path = folder / f'{feed}.csv'
        with path.open('w', newline='', encoding='ascii') as handle:
            writer = csv.writer(handle, lineterminator='\n')
            writer.writerow(COLUMNS)
            # All data after the worked move uses the final quoted level.
            for quarter in range(4 * 810):
                seconds, remainder = divmod(quarter, 4)
                close = ((quarter + 2) // 60 + 1) * 15
                bid = {510: '179.89', 525: '180.00', 540: '180.10', 555: '180.19',
                       570: '180.01', 585: '179.98', 600: '180.05'}.get(close, '179.79')
                if 600 <= seconds < 602:
                    bid = '180.07' if bad_entry and feed == 'sip' else '180.05'
                if seconds >= 602:
                    bid = {'target': '180.21', 'stop': '179.90',
                           'timeout': '180.05', 'stale': '180.05'}[exit_pattern]
                    if exit_pattern == 'stale' and seconds >= 610:
                        break
                stamp = format_time(start + seconds * SECOND + remainder * SECOND // 4)
                writer.writerow((stamp, bid, Decimal(bid) + Decimal('0.01'), 200, 200))
        paths[feed] = {'path': path.name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
    manifest = {'schema_version': 1, 'symbol': 'NVDA', 'kind': 'synthetic',
                'provenance': 'Invented quotes, only for software verification',
                'policy': json.loads((ROOT / 'examples/intraday/policy.json').read_text()),
                'sessions': [{'date': '2026-11-25', 'open': opening, 'close': '2026-11-25T21:00:00Z', **paths}]}
    path = folder / 'manifest.json'
    path.write_text(json.dumps(manifest, indent=2) + '\n')
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path)
    args = parser.parse_args()
    base = ROOT / '.research-output'
    base.mkdir(exist_ok=True)
    folder = args.output_dir or Path(tempfile.mkdtemp(prefix='nvda-demo-', dir=base))
    if args.output_dir:
        folder.mkdir(parents=True)
    manifest = synthetic_session(folder)
    archive = folder / 'quant-system.pyz'
    build(archive)

    def run(command, expected=0):
        result = subprocess.run([sys.executable, str(archive.resolve()), *map(str, command)],
                                cwd=folder, capture_output=True, text=True)
        if result.returncode != expected:
            raise RuntimeError(result.stderr or result.stdout)

    first, second = (folder / f'{name}.json' for name in ('replay', 'repeat'))
    for output in (first, second):
        run(('intraday', 'replay', '--manifest', manifest.resolve(), '--output', output.resolve()))
    report = json.loads(first.read_text())
    if report['summary']['round_trips'] != 1 or first.read_bytes() != second.read_bytes():
        raise RuntimeError('synthetic trade or deterministic replay failed')
    fixtures = sorted((ROOT / 'examples/control').glob('A*.json'))
    for fixture in fixtures:
        run(('control', 'replay', '--fixture', fixture, '--output',
             (folder / f'{fixture.stem}.json').resolve()), 2 if fixture.stem == 'A03' else 0)
    summary = {'status': 'offline_workflows_passed', 'data_kind': 'synthetic',
               'control_scenarios': len(fixtures), 'round_trips': 1,
               'replay': str(first.resolve()), 'net_pnl': report['summary']['net']}
    (folder / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()
