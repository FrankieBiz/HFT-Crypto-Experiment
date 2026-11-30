"""End-to-end tests for Rust/Python HFT ingestion, causal dataset generation, ML parity, and bootstrap."""

from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path

import numpy as np

from isonade.evaluate import aggregate_day_summaries, moving_block_bootstrap_ci, run_rust_replay
from isonade.fetch import dump_causal_dataset
from isonade.train import load_causal_binary, train_and_select_model

HFT_CLI = Path("target/release/hft_cli")


def _write_zip_csv(zip_path: Path, inner_name: str, lines: list[str]) -> None:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(inner_name, "\n".join(lines) + "\n")


def _build_synthetic_market_zips(base_dir: Path, start_ms: int, n_steps: int = 300) -> tuple[Path, Path, Path, Path]:
    rng = np.random.default_rng(42)
    t_bt = ["update_id,best_bid_price,best_bid_qty,best_ask_price,best_ask_qty,transaction_time,event_time"]
    t_tr = ["agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker"]
    l_bt = ["update_id,best_bid_price,best_bid_qty,best_ask_price,best_ask_qty,transaction_time,event_time"]
    l_tr = ["agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker"]

    l_mid = 50000.0
    t_mid = 50000.0
    for i in range(n_steps):
        ts = start_ms + i * 200
        shock = rng.normal(0.0, 1.2)
        l_mid += shock
        # Target lags leader slightly + mean-reverts toward leader
        t_mid += 0.6 * (l_mid - t_mid) + rng.normal(0.0, 0.25)

        l_bid = round(l_mid - 0.05, 1)
        l_ask = round(l_mid + 0.05, 1)
        t_bid = round(t_mid - 0.3, 1)
        t_ask = round(t_mid + 0.3, 1)

        l_bt.append(f"{1000+i},{l_bid:.2f},1.5,{l_ask:.2f},1.4,{ts},{ts+5}")
        t_bt.append(f"{2000+i},{t_bid:.2f},0.4,{t_ask:.2f},0.4,{ts+8},{ts+14}")

        is_sell = "true" if shock < 0 else "false"
        l_tr.append(f"{3000+i},{l_mid:.2f},0.2,{i},{i},{ts},{is_sell}")
        if i % 2 == 0:
            px = t_bid if is_sell == "true" else t_ask
            t_tr.append(f"{4000+i},{px:.2f},0.6,{i},{i},{ts+10},{is_sell}")

    p1 = base_dir / "t_bt.zip"
    p2 = base_dir / "t_tr.zip"
    p3 = base_dir / "l_bt.zip"
    p4 = base_dir / "l_tr.zip"
    _write_zip_csv(p1, "t_bt.csv", t_bt)
    _write_zip_csv(p2, "t_tr.csv", t_tr)
    _write_zip_csv(p3, "l_bt.csv", l_bt)
    _write_zip_csv(p4, "l_tr.csv", l_tr)
    return p1, p2, p3, p4


def test_end_to_end_ingest_train_and_replay(tmp_path: Path) -> None:
    assert HFT_CLI.exists(), "Build release binary first with cargo build --release"
    z_tr = _build_synthetic_market_zips(tmp_path / "raw_tr", 1_700_000_000_000, n_steps=400)
    z_va = _build_synthetic_market_zips(tmp_path / "raw_va", 1_700_000_200_000, n_steps=400)

    tape_tr = tmp_path / "tr.htick"
    tape_va = tmp_path / "va.htick"
    for zips, out_t in [(z_tr, tape_tr), (z_va, tape_va)]:
        subprocess.run(
            [
                str(HFT_CLI),
                "ingest",
                "--out",
                str(out_t),
                "--tick-size",
                "0.1",
                "--lot-size",
                "0.001",
                "--target-book",
                str(zips[0]),
                "--target-trades",
                str(zips[1]),
                "--leader-book",
                str(zips[2]),
                "--leader-trades",
                str(zips[3]),
                "--skip-checksums",
            ],
            check=True,
            capture_output=True,
        )

    b_tr, m_tr = tmp_path / "tr.bin", tmp_path / "tr.meta.json"
    b_va, m_va = tmp_path / "va.bin", tmp_path / "va.meta.json"
    dump_causal_dataset(tape_tr, b_tr, m_tr, HFT_CLI, sample_interval_ms=200)
    dump_causal_dataset(tape_va, b_va, m_va, HFT_CLI, sample_interval_ms=200)

    X_tr, y_tr, _ = load_causal_binary(b_tr, m_tr)
    assert X_tr.shape[1] == 28
    assert y_tr.shape[1] == 8
    assert len(X_tr) > 50

    model_path = tmp_path / "model.json"
    tr_res = train_and_select_model("TESTUSDC", [(b_tr, m_tr)], [(b_va, m_va)], model_path)
    assert model_path.exists()
    assert tr_res.selected_kind in {"ridge", "mlp", "gbdt"}

    strat_cfg = {
        "strategy_kind": "hawkes_hybrid",
        "order_notional_usd": 1500.0,
        "max_pos_notional_usd": 6000.0,
        "min_half_spread_bps": 0.4,
        "spread_capture_mult": 0.35,
        "vol_spread_mult": 0.2,
        "gamma_bps": 1.2,
        "toxic_cancel_bps": 0.5,
        "hawkes_toxic_thresh": 0.65,
        "toxic_widen_mult": 2.0,
        "max_toxic_prob": 0.85,
        "min_improve_spread_ticks": 2,
        "reprice_deadband_ticks": 1,
        "min_quote_life_ms": 50,
        "decision_interval_ms": 10,
        "enable_taker": False,
        "taker_edge_buffer_bps": 1.5,
        "taker_fee_bps": 4.0,
        "taker_cooldown_ms": 500,
        "online_rls_lr": 0.01,
        "max_feed_stale_ms": 2000,
        "fair_alpha_scale": 1.0,
        "w_basis": 0.5,
        "w_leader_micro": 0.25,
        "w_leader_ret": 0.25,
        "w_hawkes": 0.2,
    }
    summary = run_rust_replay(HFT_CLI, tape_va, strat_cfg, tmp_path / "tmp", "test_run", model_json=model_path)
    assert summary["total_ticks"] > 500
    assert summary["fills_total"] > 0
    assert summary["avg_strategy_latency_ns"] < 200_000  # < 200 µs even in worst noise


def test_moving_block_bootstrap_deterministic_and_bounded() -> None:
    arr = np.array([1.0, 2.0, 3.0, -0.5, 1.5, 2.5, 0.0, 1.0, 2.0, 1.2])
    c1 = moving_block_bootstrap_ci(arr, block_len=3, n_resamples=1000, seed=123)
    c2 = moving_block_bootstrap_ci(arr, block_len=3, n_resamples=1000, seed=123)
    assert c1 == c2
    assert c1["p05"] <= c1["p50"] <= c1["p95"]
    agg = aggregate_day_summaries(
        [
            {
                "minute_pnl_usd": arr.tolist(),
                "net_pnl_usd": float(arr.sum()),
                "gross_pnl_usd": float(arr.sum()) + 1.0,
                "total_fees_usd": 1.0,
                "gross_volume_usd": 10000.0,
                "fills_total": 10,
                "maker_fills": 10,
                "taker_fills": 0,
                "cancel_race_fills": 0,
                "post_only_rejects": 0,
                "orders_submitted": 12,
                "cancels_sent": 2,
                "mean_spread_capture_bps": 0.5,
                "mean_adverse_2s_bps": -0.1,
                "mean_net_markout_500ms_bps": 0.4,
                "mean_net_markout_2s_bps": 0.4,
                "mean_net_markout_10s_bps": 0.3,
                "avg_strategy_latency_ns": 1500.0,
                "p99_strategy_latency_ns": 4000,
            }
        ],
        capital_usd=25000.0,
        n_trials=1,
    )
    assert abs(agg["net_pnl_usd"] - float(arr.sum())) < 1e-9
