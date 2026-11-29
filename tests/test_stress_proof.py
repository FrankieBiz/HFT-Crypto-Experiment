"""Regression and reproducibility proof tests for scripts/market_stress_suite.py."""

import json
from pathlib import Path
import unittest

from scripts.market_stress_suite import render_markdown_proof, run_stress_suite

ROOT = Path(__file__).resolve().parents[1]
PROOF_JSON = ROOT / 'docs' / 'proof' / 'stress_results.json'
PROOF_MD = ROOT / 'docs' / 'proof' / 'OFFLINE_STRESS_PROOF.md'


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
        self.assertGreaterEqual(fresh['assertion_count'], 22)
        self.assertFalse(fresh['live_orders_enabled'])
        self.assertEqual(fresh['external_network_calls'], 0)
        self.assertEqual(fresh['strategy_validation'], 'unproven')

        self._assert_close_tree(fresh, checked_in)
        self.assertEqual(
            render_markdown_proof(checked_in),
            PROOF_MD.read_text(encoding='utf-8'),
            'docs/proof/OFFLINE_STRESS_PROOF.md drifted from docs/proof/stress_results.json',
        )
