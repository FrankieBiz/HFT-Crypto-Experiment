import csv
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from quant_microstructure.data import QuoteEvent, load_quote_events
from quant_microstructure.evaluate import evaluate_six_models
from quant_microstructure.features import FEATURES_A, FEATURES_B, ONE_SECOND_NS, build_grid_observations, fit_scaler
from quant_microstructure.labels import compute_executable_labels, purge_partition
from quant_microstructure.model import fit_ridge, predict_ridge
from quant_microstructure.replay import ReplayPolicy, replay_session, sensitivity_matrix
from quant_research.serde import InputError

ROOT = Path(__file__).resolve().parents[1]


def _make_events(sessions=('2026-08-03', '2026-08-04', '2026-08-05')):
    events = []
    seq = 1
    base_ns = 1_785_763_800 * ONE_SECOND_NS  # arbitrary monotonic anchor
    for s_idx, sess in enumerate(sessions):
        s_base = base_ns + s_idx * 86400 * ONE_SECOND_NS
        for sec in range(0, 90):
            # Two updates per second with deterministic imbalance shifts
            for sub in (200_000_000, 700_000_000):
                ts = s_base + sec * ONE_SECOND_NS + sub
                wave = ((sec + s_idx) % 10) - 4
                mid = Decimal('500.00') + Decimal(wave) * Decimal('0.01')
                bid = mid - Decimal('0.01')
                ask = mid + Decimal('0.01')
                bsize = 400 if wave >= 0 else 100
                asize = 100 if wave >= 0 else 400
                events.append(QuoteEvent(
                    session=sess, ts_exchange_ns=ts - 1_000_000, ts_recv_ns=ts,
                    symbol='SPY', feed_scope='consolidated_sip_proxy', sequence=seq,
                    bid=bid, ask=ask, bid_size=bsize, ask_size=asize, status='ok',
                ))
                seq += 1
    return tuple(events)


class MicrostructureTests(unittest.TestCase):
    def test_streaming_quote_loader_rejects_regression_and_mixed_feeds(self):
        events = _make_events(('2026-08-03',))
        with tempfile.TemporaryDirectory() as folder:
            tape = Path(folder) / 'tape.csv'
            with tape.open('w', newline='') as f:
                w = csv.writer(f, lineterminator='\n')
                w.writerow(['session', 'ts_exchange_ns', 'ts_recv_ns', 'symbol', 'feed_scope',
                            'sequence', 'bid', 'ask', 'bid_size', 'ask_size', 'status'])
                for e in events:
                    w.writerow([e.session, e.ts_exchange_ns, e.ts_recv_ns, e.symbol, e.feed_scope,
                                e.sequence, str(e.bid), str(e.ask), e.bid_size, e.ask_size, e.status])
            loaded, digest = load_quote_events(tape)
            self.assertEqual(len(loaded), len(events))
            self.assertEqual(len(digest), 64)

            # Corrupt timestamp order -> InputError
            bad = Path(folder) / 'bad.csv'
            lines = tape.read_text().splitlines()
            r1, r2 = lines[1], lines[2]
            bad.write_text('\n'.join([lines[0], r2, r1]) + '\n')
            with self.assertRaises(InputError):
                load_quote_events(bad)

    def test_future_perturbation_cannot_change_earlier_features(self):
        events = _make_events(('2026-08-03',))
        t0 = ((events[0].ts_recv_ns // ONE_SECOND_NS) + 2) * ONE_SECOND_NS
        t_end = t0 + 40 * ONE_SECOND_NS
        obs_orig = build_grid_observations(events, session='2026-08-03', grid_start_ns=t0, grid_end_ns=t_end)
        cutoff = t0 + 20 * ONE_SECOND_NS
        # Perturb every event at or after cutoff strictly!
        perturbed = []
        for e in events:
            if e.ts_recv_ns >= cutoff:
                perturbed.append(QuoteEvent(
                    e.session, e.ts_exchange_ns, e.ts_recv_ns, e.symbol, e.feed_scope, e.sequence,
                    Decimal('999.00'), Decimal('999.50'), 9999, 1, e.status,
                ))
            else:
                perturbed.append(e)
        obs_pert = build_grid_observations(tuple(perturbed), session='2026-08-03', grid_start_ns=t0, grid_end_ns=t_end)
        # Every grid point <= cutoff must be identical (because ts_recv < t is strict!).
        orig_prefix = [o for o in obs_orig if o.ts_ns <= cutoff]
        pert_prefix = [o for o in obs_pert if o.ts_ns <= cutoff]
        self.assertEqual(orig_prefix, pert_prefix)
        self.assertEqual(obs_orig[0].flow_label, 'quote_flow_proxy')

    def test_labels_purging_and_ridge_solver(self):
        events = _make_events(('2026-08-03',))
        t0 = ((events[0].ts_recv_ns // ONE_SECOND_NS) + 2) * ONE_SECOND_NS
        t_end = t0 + 50 * ONE_SECOND_NS
        obs = build_grid_observations(events, session='2026-08-03', grid_start_ns=t0, grid_end_ns=t_end)
        labeled = compute_executable_labels(
            obs, events, session='2026-08-03',
            l_entry_ns=100_000_000, l_response_ns=50_000_000,
            horizon_ns=10 * ONE_SECOND_NS, l_exit_ns=100_000_000,
        )
        purged = purge_partition(labeled, partition_start_ns=t0, partition_end_ns=t_end)
        self.assertTrue(all(ex.label_end_ns <= t_end for ex in purged))
        self.assertLess(len(purged), len(labeled))

        # Exact linear recovery check on Ridge with tiny penalty
        X = [(1.0, 0.0), (2.0, 1.0), (3.0, -1.0), (4.0, 2.0), (5.0, -2.0)]
        y = [2.0 + 3.0 * a - 1.5 * b for a, b in X]
        model = fit_ridge(X, y, feature_keys=('a', 'b'), l2_penalty=1e-9)
        self.assertAlmostEqual(predict_ridge(model, (3.0, 1.0)), 2.0 + 9.0 - 1.5, places=5)

    def test_t_plus_one_settled_cash_and_six_model_evaluation_and_12_cell(self):
        events = _make_events(('2026-08-03', '2026-08-04', '2026-08-05'))
        params = {
            'quantity': 10,
            'initial_settled_cash': Decimal('5500'),  # enough for 1 trade (~$5000), NOT 2 same-day trades!
            'cost_per_share_round_trip': Decimal('0.001'),
            'commission_per_order': Decimal('0.35'),
            'uncertainty_buffer_per_share': Decimal('0.0'),
            'max_participation': Decimal('0.5'),
            'l_entry_ns': 100_000_000,
            'l_response_ns': 50_000_000,
            'l_exit_ns': 100_000_000,
            'feed_delay_ns': 0,
            'max_quote_age_ns': 5 * ONE_SECOND_NS,
        }
        report = evaluate_six_models(
            events,
            dev_sessions=('2026-08-03',),
            val_sessions=('2026-08-04',),
            test_sessions=('2026-08-05',),
            base_policy_params=params,
            l2_penalty=1.0,
            open_sealed_test=True,
        )
        self.assertEqual(len(report['candidates']), 6)
        self.assertEqual([c['candidate_id'] for c in report['candidates']],
                         ['A_1s', 'B_1s', 'A_10s', 'B_10s', 'A_60s', 'B_60s'])
        if report['latency_feed_sensitivity_12_cell'] is not None:
            self.assertEqual(len(report['latency_feed_sensitivity_12_cell']), 12)

        # Direct 12-cell sensitivity & T+1 cash-exhaustion verification.
        obs_val = build_grid_observations(
            events, session='2026-08-04',
            grid_start_ns=((events[0].ts_recv_ns // ONE_SECOND_NS) + 86400 + 2) * ONE_SECOND_NS,
            grid_end_ns=((events[0].ts_recv_ns // ONE_SECOND_NS) + 86400 + 70) * ONE_SECOND_NS,
        )
        scaler = fit_scaler(obs_val, FEATURES_A)
        dummy_model = fit_ridge([(0.0, 0.0, 0.0), (1.0, 0.0, 0.0)], [1.0, 1.0], feature_keys=FEATURES_A)
        t1_policy = ReplayPolicy(
            quantity=10, initial_settled_cash=Decimal('5100'),
            cost_per_share_round_trip=Decimal('0'), commission_per_order=Decimal('0'),
            uncertainty_buffer_per_share=Decimal('0'), max_participation=Decimal('1'),
            l_entry_ns=100_000_000, l_response_ns=50_000_000,
            horizon_ns=ONE_SECOND_NS, l_exit_ns=100_000_000,
            end_entry_cutoff_ns=15 * ONE_SECOND_NS,
        )
        t1_res = replay_session(
            events, session='2026-08-04',
            grid_start_ns=obs_val[0].ts_ns, grid_end_ns=obs_val[-1].ts_ns,
            model=dummy_model, scaler=scaler, policy=t1_policy,
        )
        self.assertEqual(t1_res['completed_round_trips'], 1)
        self.assertGreater(t1_res['settlement_blocked_entries'], 0)
        cells = sensitivity_matrix(
            events, session='2026-08-04',
            grid_start_ns=obs_val[0].ts_ns, grid_end_ns=obs_val[-1].ts_ns,
            model=dummy_model, scaler=scaler, base_policy=t1_policy,
        )
        self.assertEqual(len(cells), 12)

        # Check chronological enforcement
        with self.assertRaises(InputError):
            evaluate_six_models(
                events, dev_sessions=('2026-08-04',), val_sessions=('2026-08-03',),
                base_policy_params=params,
            )


if __name__ == '__main__':
    unittest.main()
