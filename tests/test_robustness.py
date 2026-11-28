from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from quant_research.config import parse_config
from quant_research.data import load_dataset
from quant_research.evaluation import parse_protocol
from quant_research.robustness import (
    cpcv_evaluate,
    deflated_sharpe_ratio,
    paired_block_resampling,
    probabilistic_sharpe_ratio,
    walk_forward_diagnostics,
)
from quant_research.serde import InputError

ROOT = Path(__file__).resolve().parents[1]


class RobustnessTests(unittest.TestCase):
    def test_walk_forward_and_cpcv_stay_strictly_pre_holdout(self):
        dataset = load_dataset(ROOT / 'examples/synthetic_spy_daily.csv',
                               ROOT / 'examples/synthetic_spy_manifest.json')
        config = parse_config(json.loads((ROOT / 'examples/research_config.json').read_text()))
        protocol = parse_protocol(json.loads((ROOT / 'examples/synthetic_protocol.json').read_text()), dataset)
        wf = walk_forward_diagnostics(
            dataset, config, protocol, 'code-1',
            train_min_sessions=20, step_sessions=20, block_size=5, bootstrap_samples=50,
        )
        self.assertTrue(wf['diagnostic_only'])
        self.assertGreaterEqual(wf['fold_count'], 2)
        for fold in wf['folds']:
            self.assertLessEqual(fold['test_end'], protocol.validation_end)

        cpcv = cpcv_evaluate(dataset, config, protocol, 'code-1', n_groups=6, k_test=2, purge_sessions=2)
        self.assertTrue(cpcv['diagnostic_only'])
        self.assertEqual(cpcv['split_count'], 15)  # C(6, 2) = 15
        self.assertTrue(Decimal('0') <= cpcv['pbo'] <= Decimal('1'))
        self.assertIn('dsr', cpcv['deflated_sharpe'])

    def test_paired_block_resampling_is_seed_deterministic(self):
        a = tuple(Decimal('0.015') if i % 2 == 0 else Decimal('-0.003') for i in range(40))
        b = tuple(Decimal('0.002') for _ in range(40))
        r1 = paired_block_resampling(a, b, block_size=4, samples=100, seed=42)
        r2 = paired_block_resampling(a, b, block_size=4, samples=100, seed=42)
        self.assertEqual(r1, r2)
        self.assertGreater(r1['trend_outperforms_fraction'], Decimal('0.5'))

    def test_psr_and_dsr_bounds(self):
        positive = [Decimal('0.005'), Decimal('0.004'), Decimal('0.006'), Decimal('0.003')] * 20
        flat_or_noisy = [Decimal('0.001'), Decimal('-0.002'), Decimal('0.002'), Decimal('-0.001')] * 20
        psr = probabilistic_sharpe_ratio(positive)
        self.assertGreater(psr['psr'], Decimal('0.95'))
        dsr = deflated_sharpe_ratio([positive, flat_or_noisy], 0)
        self.assertGreater(dsr['dsr'], Decimal('0.9'))
        with self.assertRaises(InputError):
            probabilistic_sharpe_ratio([Decimal('0.01')])


if __name__ == '__main__':
    unittest.main()
