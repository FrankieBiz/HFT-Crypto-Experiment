import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DemoTests(unittest.TestCase):
    def test_nvda_demo_replays_one_trade_deterministically(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'demo'
            result = subprocess.run([sys.executable, str(ROOT / 'scripts/demo.py'),
                                     '--output-dir', str(output)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            summary = json.loads((output / 'summary.json').read_text())
            self.assertEqual(summary['control_scenarios'], 14)
            self.assertEqual(summary['round_trips'], 1)
            self.assertFalse((output / 'A03.json').exists())
            first = output / 'replay.json'
            self.assertEqual(first.read_bytes(), (output / 'repeat.json').read_bytes())
            report = json.loads(first.read_text())
            self.assertEqual(report['kind'], 'synthetic')
            self.assertEqual([order['side'] for order in report['days'][0]['orders']], ['BUY', 'SELL'])
