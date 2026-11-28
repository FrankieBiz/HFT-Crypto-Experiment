from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from quant_evidence.assessment import assess
from quant_evidence.inputs import parse_input
from quant_research.serde import InputError

ROOT = Path(__file__).resolve().parents[1]


class EvidenceTests(unittest.TestCase):
    def test_single_outlier_day_produces_inconclusive_bootstrap(self):
        raw = json.loads((ROOT / 'examples/evidence/synthetic.json').read_text())
        report = assess(parse_input(raw))
        self.assertEqual(report['status'], 'diagnostic_only')
        self.assertFalse(report['promotion_allowed'])
        self.assertFalse(report['g3_complete'])
        # 29 zero-net days + 1 +$30 day -> 5th percentile moving block lower bound is 0 -> inconclusive.
        self.assertEqual(report['numeric_assessment'], 'inconclusive')
        self.assertIn('bootstrap_bound_not_positive', report['reasons'])

    def test_precedence_constraint_failure_and_unbounded_outage(self):
        raw = json.loads((ROOT / 'examples/evidence/synthetic.json').read_text())
        for name in raw['scenarios']:
            for row in raw['scenarios'][name]:
                row['gross_pnl'] = '12'
        self.assertEqual(assess(parse_input(raw))['numeric_assessment'], 'meets_pilot_numeric_criteria')

        unbounded = json.loads(json.dumps(raw))
        unbounded['scenarios']['primary'][5]['outcome_bounded'] = False
        unbounded['scenarios']['primary'][5]['gross_pnl'] = None
        unbounded['scenarios']['primary'][5]['quality_notes'] = 'feed outage'
        self.assertEqual(assess(parse_input(unbounded))['numeric_assessment'], 'inconclusive')

        unbounded['scenarios']['tail_delay'][0]['constraints_satisfied'] = False
        unbounded['scenarios']['tail_delay'][0]['quality_notes'] = 'cash breach'
        self.assertEqual(assess(parse_input(unbounded))['numeric_assessment'], 'reject')

    def test_cli_runs_offline(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'evid.json'
            res = subprocess.run(
                [sys.executable, '-m', 'quant_evidence', 'assess',
                 '--input', str(ROOT / 'examples/evidence/synthetic.json'),
                 '--output', str(out)],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(out.read_text())['numeric_assessment'], 'inconclusive')


if __name__ == '__main__':
    unittest.main()
