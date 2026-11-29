"""Regression and reproducibility proof tests for scripts/market_stress_suite.py."""

import json
from pathlib import Path
import unittest

from scripts.market_stress_suite import render_markdown_proof, run_stress_suite
from scripts.quant_committee_study import _generate_10y_equity_steps, _tearsheet_stats

ROOT = Path(__file__).resolve().parents[1]
PROOF_JSON = ROOT / 'docs' / 'proof' / 'stress_results.json'
PROOF_MD = ROOT / 'docs' / 'proof' / 'OFFLINE_STRESS_PROOF.md'
IC_JSON = ROOT / 'docs' / 'proof' / 'ic_study_results.json'
IC_HTML = ROOT / 'docs' / 'proof' / 'ic_tearsheet.html'
IC_MD = ROOT / 'docs' / 'proof' / 'INSTITUTIONAL_STRATEGY_REPORT.md'
SCREENSHOTS = (
    '01_ic_tearsheet_overview.png',
    '02_ic_regimes_robustness.png',
    '03_ic_microstructure_execution.png',
    '04_workbench_research_lab.png',
    '05_workbench_microstructure.png',
    '06_quant_view_static_report.png',
    '07_workbench_multi_asset.png',
    '08_workbench_closed_loop_oms.png',
)


class StressProofTests(unittest.TestCase):
    def _assert_close_tree(self, actual, expected, path='root'):
        if isinstance(expected, float) or isinstance(actual, float):
            self.assertAlmostEqual(float(actual), float(expected), places=6, msg=f'float drift at {path}')
            return
        if isinstance(expected, dict):
            self.assertIsInstance(actual, dict, msg=f'expected dict at {path}')
            self.assertEqual(set(actual.keys()), set(expected.keys()), msg=f'key mismatch at {path}')
            for key in expected:
                if key == 'summary_sha256':
                    continue
                self._assert_close_tree(actual[key], expected[key], f'{path}.{key}')
            return
        if isinstance(expected, list):
            self.assertIsInstance(actual, list, msg=f'expected list at {path}')
            self.assertEqual(len(actual), len(expected), msg=f'length mismatch at {path}')
            for idx, (a_item, e_item) in enumerate(zip(actual, expected)):
                self._assert_close_tree(a_item, e_item, f'{path}[{idx}]')
            return
        self.assertEqual(actual, expected, msg=f'exact mismatch at {path}')

    def test_market_stress_suite_matches_checked_in_proof(self):
        self.assertTrue(PROOF_JSON.is_file(), 'missing checked-in stress_results.json')
        self.assertTrue(PROOF_MD.is_file(), 'missing checked-in OFFLINE_STRESS_PROOF.md')

        checked_in = json.loads(PROOF_JSON.read_text(encoding='utf-8'))
        fresh = run_stress_suite()

        self.assertTrue(fresh['all_assertions_passed'])
        self.assertEqual(fresh['passed_count'], fresh['assertion_count'])
        self.assertGreaterEqual(fresh['assertion_count'], 24)
        self.assertFalse(fresh['live_orders_enabled'])
        self.assertEqual(fresh['external_network_calls'], 0)
        self.assertEqual(fresh['strategy_validation'], 'unproven')

        self._assert_close_tree(fresh, checked_in)
        self.assertEqual(
            render_markdown_proof(checked_in),
            PROOF_MD.read_text(encoding='utf-8'),
            'docs/proof/OFFLINE_STRESS_PROOF.md drifted from docs/proof/stress_results.json',
        )

    def test_institutional_committee_artifacts_and_screenshots_present(self):
        self.assertTrue(IC_JSON.is_file(), 'missing checked-in ic_study_results.json')
        self.assertTrue(IC_HTML.is_file(), 'missing checked-in ic_tearsheet.html')
        self.assertTrue(IC_MD.is_file(), 'missing checked-in INSTITUTIONAL_STRATEGY_REPORT.md')

        ic = json.loads(IC_JSON.read_text(encoding='utf-8'))
        self.assertEqual(ic['mode'], 'offline_institutional_committee_study')
        self.assertEqual(ic['strategy_validation'], 'unproven')
        self.assertEqual(ic['external_network_calls'], 0)
        self.assertFalse(ic['live_orders_enabled'])
        self.assertEqual(ic['single_asset_10y']['sessions'], 2310)
        self.assertEqual(ic['multi_asset_5y']['sessions'], 1200)
        self.assertEqual(len(_generate_10y_equity_steps()), 2520)

        sample_stats = _tearsheet_stats(
            [{'nav': '105.00', 'shares': 1}, {'nav': '99.75', 'shares': 1}, {'nav': '110.25', 'shares': 0}],
            '100.00',
            [{'quantity': 1, 'fill_price': '100.00'}],
        )
        self.assertEqual(sample_stats['sessions'], 3)
        self.assertAlmostEqual(sample_stats['total_return'], 0.1025, places=6)
        self.assertAlmostEqual(sample_stats['max_drawdown'], 0.05, places=6)

        report_text = IC_MD.read_text(encoding='utf-8')
        html_text = IC_HTML.read_text(encoding='utf-8')
        self.assertIn('<svg', html_text)
        self.assertIn('UNPROVEN', report_text.upper())
        for name in SCREENSHOTS:
            png = ROOT / 'docs' / 'proof' / 'screenshots' / name
            self.assertTrue(png.is_file(), f'missing screenshot {png}')
            raw = png.read_bytes()
            self.assertTrue(raw.startswith(b'\x89PNG\r\n\x1a\n'), f'invalid PNG header for {name}')
            self.assertGreater(len(raw), 50_000, f'suspiciously tiny screenshot {name}')
            self.assertIn(f'screenshots/{name}', report_text)
