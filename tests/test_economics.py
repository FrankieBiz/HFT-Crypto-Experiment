from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from quant_economics.inputs import parse_config
from quant_economics.model import assess
from quant_research.serde import InputError

ROOT = Path(__file__).resolve().parents[1]


class EconomicsTests(unittest.TestCase):
    def test_break_even_and_funding_bound_on_synthetic_fixture(self):
        raw = json.loads((ROOT / 'examples/economics/synthetic.json').read_text())
        report = assess(parse_config(raw))
        self.assertEqual(report['status'], 'conditional_analysis')
        self.assertFalse(report['g0_complete'])
        # Daily recurring overhead: 44 / 22 = 2
        self.assertEqual(report['daily_recurring_cost'], Decimal('2'))
        # Check positive break-even has negative daily net one increment lower.
        for row in report['rows']:
            if row['round_trips_per_session'] > 0:
                self.assertGreaterEqual(row['daily_net_at_required_move'], Decimal('0'))
                if row['daily_net_one_increment_lower'] is not None:
                    self.assertLess(row['daily_net_one_increment_lower'], Decimal('0'))

    def test_cli_publishes_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'econ.json'
            res = subprocess.run(
                [sys.executable, '-m', 'quant_economics', 'assess',
                 '--config', str(ROOT / 'examples/economics/synthetic.json'),
                 '--output', str(out)],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(out.is_file())
            again = subprocess.run(
                [sys.executable, '-m', 'quant_economics', 'assess',
                 '--config', str(ROOT / 'examples/economics/synthetic.json'),
                 '--output', str(out)],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertEqual(again.returncode, 2)

    def test_invalid_inputs_rejected(self):
        raw = json.loads((ROOT / 'examples/economics/synthetic.json').read_text())
        bad = dict(raw, instrument='QQQ')
        with self.assertRaises(InputError):
            parse_config(bad)


if __name__ == '__main__':
    unittest.main()
