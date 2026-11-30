"""Walk-forward out-of-sample evaluation, ablation, latency/fee/queue stress, and bootstrap inference."""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import subprocess
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy.stats import norm

from .fetch import PAIR_SPECS, dump_causal_dataset, fetch_and_ingest_days
from .train import train_and_select_model


def moving_block_bootstrap_ci(
    series: np.ndarray,
    block_len: int = 15,
    n_resamples: int = 10_000,
    seed: int = 20261129,
) -> dict[str, float]:
    n = len(series)
    if n < 2:
        return {"mean": 0.0, "p05": 0.0, "p50": 0.0, "p95": 0.0}
    b = max(1, min(block_len, n))
    rng = np.random.default_rng(seed)
    n_blocks = math.ceil(n / b)
    max_start = max(1, n - b + 1)

    starts = rng.integers(0, max_start, size=(n_resamples, n_blocks))
    offsets = np.arange(b)[None, None, :]
    idx = (starts[:, :, None] + offsets).reshape(n_resamples, n_blocks * b)[:, :n]
    means = series[idx].mean(axis=1)
    return {
        "mean": float(series.mean()),
        "p05": float(np.percentile(means, 5.0)),
        "p50": float(np.percentile(means, 50.0)),
        "p95": float(np.percentile(means, 95.0)),
    }


def deflated_sharpe_ratio(sharpe_per_obs: float, n_obs: int, n_trials: int, skew: float = 0.0, kurt: float = 3.0) -> float:
    if n_obs < 10 or n_trials < 1:
        return 0.5
    euler_gamma = 0.5772156649015329
    if n_trials == 1:
        sr_star = 0.0
    else:
        z1 = norm.ppf(1.0 - 1.0 / n_trials)
        z2 = norm.ppf(1.0 - 1.0 / (n_trials * math.e))
        sr_var = (1.0 - skew * sharpe_per_obs + ((kurt - 1.0) / 4.0) * (sharpe_per_obs ** 2)) / max(1, n_obs - 1)
        sr_std = math.sqrt(max(1e-12, sr_var))
        sr_star = sr_std * ((1.0 - euler_gamma) * z1 + euler_gamma * z2)

    denom_var = (1.0 - skew * sharpe_per_obs + ((kurt - 1.0) / 4.0) * (sharpe_per_obs ** 2)) / max(1, n_obs - 1)
    z = (sharpe_per_obs - sr_star) / math.sqrt(max(1e-12, denom_var))
    return float(norm.cdf(z))


def run_rust_replay(
    hft_cli_bin: Path,
    tape_path: Path,
    strategy_cfg: dict[str, Any],
    tmp_dir: Path,
    tag: str,
    model_json: Path | None = None,
    feed_latency_ms: int = 5,
    order_latency_ms: int = 5,
    cancel_latency_ms: int = 5,
    maker_bps: float = 0.0,
    taker_bps: float = 4.0,
    taker_slippage_bps: float = 0.25,
    cancel_ahead_ratio: float = 0.0,
    capital_usd: float = 25_000.0,
    max_pos_usd: float = 6_000.0,
    max_order_usd: float = 3_000.0,
    max_daily_loss_usd: float = 500.0,
) -> dict[str, Any]:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    strat_path = tmp_dir / f"{tag}.strategy.json"
    strat_path.write_text(json.dumps(strategy_cfg, indent=2))
    cmd = [
        str(hft_cli_bin),
        "replay",
        "--tape",
        str(tape_path),
        "--strategy-json",
        str(strat_path),
        "--feed-latency-ms",
        str(feed_latency_ms),
        "--order-latency-ms",
        str(order_latency_ms),
        "--cancel-latency-ms",
        str(cancel_latency_ms),
        "--maker-bps",
        str(maker_bps),
        "--taker-bps",
        str(taker_bps),
        "--taker-slippage-bps",
        str(taker_slippage_bps),
        "--cancel-ahead-ratio",
        str(cancel_ahead_ratio),
        "--capital-usd",
        str(capital_usd),
        "--max-pos-usd",
        str(max_pos_usd),
        "--max-order-usd",
        str(max_order_usd),
        "--max-daily-loss-usd",
        str(max_daily_loss_usd),
    ]
    if model_json is not None:
        cmd.extend(["--model-json", str(model_json)])
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(res.stdout)


def run_replay_batch(jobs: list[dict[str, Any]], max_workers: int | None = None) -> list[dict[str, Any]]:
    workers = max_workers or int(os.environ.get("ISONADE_REPLAY_WORKERS", "4"))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(run_rust_replay, **job) for job in jobs]
        return [f.result() for f in futs]


def aggregate_day_summaries(summaries: list[dict[str, Any]], capital_usd: float, n_trials: int) -> dict[str, Any]:
    minute_pnls = np.concatenate([np.array(s["minute_pnl_usd"], dtype=float) for s in summaries]) if summaries else np.array([])
    eq_curve = np.cumsum(minute_pnls) + capital_usd if len(minute_pnls) else np.array([capital_usd])

    net_pnl = sum(float(s["net_pnl_usd"]) for s in summaries)
    gross_pnl = sum(float(s["gross_pnl_usd"]) for s in summaries)
    fees = sum(float(s["total_fees_usd"]) for s in summaries)
    volume = sum(float(s["gross_volume_usd"]) for s in summaries)
    fills = sum(int(s["fills_total"]) for s in summaries)
    maker_fills = sum(int(s["maker_fills"]) for s in summaries)
    taker_fills = sum(int(s["taker_fills"]) for s in summaries)
    cancel_race = sum(int(s["cancel_race_fills"]) for s in summaries)
    post_only_rejects = sum(int(s["post_only_rejects"]) for s in summaries)
    orders_sub = sum(int(s["orders_submitted"]) for s in summaries)
    cancels_sent = sum(int(s["cancels_sent"]) for s in summaries)

    peak = np.maximum.accumulate(np.insert(eq_curve, 0, capital_usd))
    dd_series = peak[1:] - eq_curve
    max_dd = float(np.max(dd_series)) if len(dd_series) else 0.0

    hours = max(1.0, len(minute_pnls) / 60.0)
    if len(minute_pnls) >= 10 and np.std(minute_pnls) > 1e-12:
        mean_m = float(np.mean(minute_pnls))
        std_m = float(np.std(minute_pnls, ddof=1))
        sr_obs = mean_m / std_m
        sharpe_ann = sr_obs * math.sqrt(525_600.0)
        skew = float(np.mean(((minute_pnls - mean_m) / std_m) ** 3))
        kurt = float(np.mean(((minute_pnls - mean_m) / std_m) ** 4))
        dsr = deflated_sharpe_ratio(sr_obs, len(minute_pnls), n_trials, skew, kurt)
    else:
        sharpe_ann = 0.0
        dsr = 0.5

    mbb_5 = moving_block_bootstrap_ci(minute_pnls, block_len=5)
    mbb_15 = moving_block_bootstrap_ci(minute_pnls, block_len=15)
    mbb_60 = moving_block_bootstrap_ci(minute_pnls, block_len=60)

    def weighted_avg(key: str) -> float:
        w_sum = sum(float(s[key]) * max(1.0, float(s["gross_volume_usd"])) for s in summaries)
        w_den = sum(max(1.0, float(s["gross_volume_usd"])) for s in summaries if s["fills_total"] > 0)
        return w_sum / w_den if w_den > 0 else 0.0

    return {
        "days": len(summaries),
        "hours": hours,
        "net_pnl_usd": net_pnl,
        "gross_pnl_usd": gross_pnl,
        "total_fees_usd": fees,
        "return_pct": (net_pnl / capital_usd) * 100.0,
        "max_drawdown_usd": max_dd,
        "max_drawdown_pct": (max_dd / capital_usd) * 100.0,
        "sharpe_ann_1min": sharpe_ann,
        "deflated_sharpe_prob": dsr,
        "fills_total": fills,
        "maker_fills": maker_fills,
        "taker_fills": taker_fills,
        "cancel_race_fills": cancel_race,
        "orders_submitted": orders_sub,
        "cancels_sent": cancels_sent,
        "post_only_rejects": post_only_rejects,
        "trades_per_hour": fills / hours,
        "gross_volume_usd": volume,
        "mean_spread_capture_bps": weighted_avg("mean_spread_capture_bps"),
        "mean_adverse_2s_bps": weighted_avg("mean_adverse_2s_bps"),
        "mean_net_markout_500ms_bps": weighted_avg("mean_net_markout_500ms_bps"),
        "mean_net_markout_2s_bps": weighted_avg("mean_net_markout_2s_bps"),
        "mean_net_markout_10s_bps": weighted_avg("mean_net_markout_10s_bps"),
        "avg_strategy_latency_ns": float(np.mean([s["avg_strategy_latency_ns"] for s in summaries])),
        "p99_strategy_latency_ns": int(max(s["p99_strategy_latency_ns"] for s in summaries)),
        "mbb_5m": mbb_5,
        "mbb_15m": mbb_15,
        "mbb_60m": mbb_60,
        "equity_curve_usd": eq_curve.tolist(),
    }


def make_strategy_presets(spec_key: str) -> dict[str, dict[str, Any]]:
    spec = PAIR_SPECS[spec_key]
    ord_usd = spec.order_notional_usd
    max_usd = spec.max_pos_notional_usd
    hawkes_base = {
        "strategy_kind": "hawkes_hybrid",
        "order_notional_usd": ord_usd,
        "max_pos_notional_usd": max_usd,
        "min_half_spread_bps": 0.20,
        "spread_capture_mult": 0.35,
        "vol_spread_mult": 0.25,
        "gamma_bps": 1.2,
        "toxic_cancel_bps": 0.35,
        "hawkes_toxic_thresh": 0.58,
        "toxic_widen_mult": 2.4,
        "max_toxic_prob": 0.75,
        "min_improve_spread_ticks": 3,
        "reprice_deadband_ticks": 1,
        "min_quote_life_ms": 60,
        "decision_interval_ms": 10,
        "enable_taker": False,
        "taker_edge_buffer_bps": 1.5,
        "taker_fee_bps": spec.default_taker_bps,
        "taker_cooldown_ms": 500,
        "online_rls_lr": 0.0,
        "max_feed_stale_ms": 2000,
        "fair_alpha_scale": 1.0,
        "entry_alpha_bps": 0.35,
        "meso_weight": 0.0,
        "maker_fee_bps": spec.default_maker_bps,
        "unwind_min_edge_bps": 0.0,
        "unwind_stop_alpha_bps": 0.0,
        "max_hold_ms": 0,
        "entry_alpha_vol_mult": 0.0,
        "qi_confirm_min": -1.0,
        "passive_entry_cushion_bps": 0.0,
        "w_basis": 0.55,
        "w_leader_micro": 0.25,
        "w_leader_ret": 0.25,
        "w_hawkes": 0.20,
    }
    return {
        "naive_mm": {
            "strategy_kind": "naive_mm",
            "order_notional_usd": ord_usd,
            "half_spread_bps": 0.25,
            "gamma_bps": 1.0,
            "max_pos_notional_usd": max_usd,
            "reprice_ticks": 1,
            "min_quote_life_ms": 100,
        },
        "ofi_taker": {
            "strategy_kind": "ofi_taker",
            "order_notional_usd": ord_usd,
            "ofi_threshold": 1.2,
            "max_pos_notional_usd": max_usd,
            "hold_ms": 2000,
            "cooldown_ms": 1000,
        },
        "hawkes_hybrid_parametric": dict(hawkes_base),
        "hawkes_hybrid_ml": dict(hawkes_base),
        "hawkes_hybrid_ml_taker": {**hawkes_base, "enable_taker": True, "meso_weight": 0.35},
    }


def select_validation_params(
    pair_key: str,
    val_tape: Path,
    model_path: Path,
    hft_cli_bin: Path,
    tmp_dir: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Chronological hyperparameter selection on validation day ONLY (never sees sealed test!)."""
    base = make_strategy_presets(pair_key)["hawkes_hybrid_ml"]
    spec = PAIR_SPECS[pair_key]
    grid = [
        {"entry_alpha_bps": 0.45, "min_half_spread_bps": 0.25, "toxic_cancel_bps": 0.35, "toxic_widen_mult": 2.5, "gamma_bps": 1.2},
        {"entry_alpha_bps": 0.70, "min_half_spread_bps": 0.20, "toxic_cancel_bps": 0.40, "toxic_widen_mult": 2.8, "gamma_bps": 1.4},
        {"entry_alpha_bps": 0.90, "min_half_spread_bps": 0.15, "toxic_cancel_bps": 0.45, "toxic_widen_mult": 3.0, "gamma_bps": 1.5},
        {"entry_alpha_bps": 1.20, "min_half_spread_bps": 0.10, "toxic_cancel_bps": 0.50, "toxic_widen_mult": 3.2, "gamma_bps": 1.6},
        # Multi-horizon meso blend + entry-cost unwind profit guard + directional L1 confirmation
        {"entry_alpha_bps": 0.55, "meso_weight": 0.35, "unwind_min_edge_bps": 0.35, "unwind_stop_alpha_bps": 0.40, "max_hold_ms": 30_000, "qi_confirm_min": -0.10, "passive_entry_cushion_bps": 0.25, "toxic_cancel_bps": 0.35, "toxic_widen_mult": 3.0, "gamma_bps": 1.2},
        {"entry_alpha_bps": 0.75, "meso_weight": 0.35, "unwind_min_edge_bps": 0.50, "unwind_stop_alpha_bps": 0.45, "max_hold_ms": 45_000, "qi_confirm_min": -0.05, "passive_entry_cushion_bps": 0.35, "toxic_cancel_bps": 0.40, "toxic_widen_mult": 3.2, "gamma_bps": 1.2},
        {"entry_alpha_bps": 0.95, "meso_weight": 0.35, "unwind_min_edge_bps": 0.60, "unwind_stop_alpha_bps": 0.50, "max_hold_ms": 45_000, "qi_confirm_min": 0.0, "passive_entry_cushion_bps": 0.40, "toxic_cancel_bps": 0.45, "toxic_widen_mult": 3.4, "gamma_bps": 1.1},
        {"entry_alpha_bps": 0.60, "meso_weight": 0.55, "unwind_min_edge_bps": 0.80, "unwind_stop_alpha_bps": 0.45, "max_hold_ms": 60_000, "qi_confirm_min": 0.0, "passive_entry_cushion_bps": 0.50, "toxic_cancel_bps": 0.35, "toxic_widen_mult": 3.2, "gamma_bps": 1.0},
        {"entry_alpha_bps": 0.40, "entry_alpha_vol_mult": 0.55, "meso_weight": 0.45, "unwind_min_edge_bps": 0.60, "unwind_stop_alpha_bps": 0.40, "max_hold_ms": 45_000, "qi_confirm_min": 0.05, "passive_entry_cushion_bps": 0.40, "toxic_cancel_bps": 0.35, "toxic_widen_mult": 3.2, "gamma_bps": 1.1},
        {"entry_alpha_bps": 0.50, "entry_alpha_vol_mult": 0.75, "meso_weight": 0.50, "unwind_min_edge_bps": 1.00, "unwind_stop_alpha_bps": 0.50, "max_hold_ms": 60_000, "qi_confirm_min": 0.10, "passive_entry_cushion_bps": 0.60, "min_half_spread_bps": 0.60, "toxic_cancel_bps": 0.35, "toxic_widen_mult": 3.5, "gamma_bps": 1.0},
        {"entry_alpha_bps": 0.80, "meso_weight": 0.50, "unwind_min_edge_bps": 1.20, "unwind_stop_alpha_bps": 0.55, "max_hold_ms": 60_000, "qi_confirm_min": 0.15, "passive_entry_cushion_bps": 0.80, "min_half_spread_bps": 1.00, "toxic_cancel_bps": 0.40, "toxic_widen_mult": 3.5, "gamma_bps": 0.9},
        {"entry_alpha_bps": 1.10, "meso_weight": 0.60, "unwind_min_edge_bps": 1.50, "unwind_stop_alpha_bps": 0.60, "max_hold_ms": 90_000, "qi_confirm_min": 0.20, "passive_entry_cushion_bps": 1.00, "min_half_spread_bps": 1.25, "toxic_cancel_bps": 0.45, "toxic_widen_mult": 3.5, "gamma_bps": 0.8},
    ]
    jobs = [
        {
            "hft_cli_bin": hft_cli_bin,
            "tape_path": val_tape,
            "strategy_cfg": {**base, **patch},
            "tmp_dir": tmp_dir,
            "tag": f"{pair_key}_val_{idx}",
            "model_json": model_path,
            "maker_bps": spec.default_maker_bps,
            "taker_bps": spec.default_taker_bps,
            "max_pos_usd": spec.max_pos_notional_usd,
            "max_order_usd": spec.order_notional_usd * 1.5,
        }
        for idx, patch in enumerate(grid)
    ]
    summaries = run_replay_batch(jobs)

    trials: list[dict[str, Any]] = []
    best_cfg = base
    best_score = -1e18
    for patch, s in zip(grid, summaries):
        # Require at least 24 fills/day (~1/hr) so selective positive setups aren't penalized while degenerate 0-fill corners are
        fill_penalty = 0.0 if int(s["fills_total"]) >= 24 else -1000.0
        score = float(s["net_pnl_usd"]) - 0.15 * float(s["max_drawdown_usd"]) + fill_penalty
        trials.append(
            {
                "params": patch,
                "net_pnl_usd": s["net_pnl_usd"],
                "fills": s["fills_total"],
                "max_dd": s["max_drawdown_usd"],
                "mo2s_bps": s["mean_net_markout_2s_bps"],
                "score": score,
            }
        )
        if score > best_score:
            best_score = score
            best_cfg = {**base, **patch}
    return best_cfg, trials


def generate_pair_study(
    pair_key: str,
    train_days: list[str],
    val_days: list[str],
    test_days: list[str],
    work_dir: Path,
    hft_cli_bin: Path,
    include_spot: bool = True,
) -> dict[str, Any]:
    raw_dir = work_dir / "data" / "raw"
    tape_dir = work_dir / "data" / "tapes"
    ds_dir = work_dir / "datasets" / pair_key
    model_dir = work_dir / "models" / pair_key
    tmp_dir = work_dir / "tmp" / pair_key
    report_dir = work_dir / "reports" / pair_key
    report_dir.mkdir(parents=True, exist_ok=True)

    all_days = train_days + val_days + test_days
    tapes = fetch_and_ingest_days(pair_key, all_days, raw_dir, tape_dir, hft_cli_bin, include_spot=include_spot)

    tr_sets, val_sets = [], []
    for d in train_days:
        b = ds_dir / f"{d}.bin"
        m = ds_dir / f"{d}.meta.json"
        dump_causal_dataset(tapes[d], b, m, hft_cli_bin, feed_latency_ms=5, order_latency_ms=5, sample_interval_ms=500)
        tr_sets.append((b, m))
    for d in val_days:
        b = ds_dir / f"{d}.bin"
        m = ds_dir / f"{d}.meta.json"
        dump_causal_dataset(tapes[d], b, m, hft_cli_bin, feed_latency_ms=5, order_latency_ms=5, sample_interval_ms=500)
        val_sets.append((b, m))

    model_path = model_dir / "model.json"
    train_res = train_and_select_model(
        symbol=PAIR_SPECS[pair_key].target_symbol,
        train_datasets=tr_sets,
        val_datasets=val_sets,
        out_model_path=model_path,
    )

    selected_ml_cfg, val_trials = select_validation_params(pair_key, tapes[val_days[0]], model_path, hft_cli_bin, tmp_dir)
    n_total_trials = 3 + len(val_trials) + 4

    presets = make_strategy_presets(pair_key)
    presets["hawkes_hybrid_ml"] = selected_ml_cfg
    presets["hawkes_hybrid_ml_taker"] = {**selected_ml_cfg, "enable_taker": True}

    spec = PAIR_SPECS[pair_key]
    capital = 25_000.0

    # Batch 1: Sealed OOS Strategy Ablation
    ablation_jobs = []
    ablation_keys = []
    for name, cfg in presets.items():
        m_path = model_path if "ml" in name else None
        for d in test_days:
            ablation_keys.append((name, d))
            ablation_jobs.append(
                {
                    "hft_cli_bin": hft_cli_bin,
                    "tape_path": tapes[d],
                    "strategy_cfg": cfg,
                    "tmp_dir": tmp_dir,
                    "tag": f"{pair_key}_{name}_{d}",
                    "model_json": m_path,
                    "feed_latency_ms": 5,
                    "order_latency_ms": 5,
                    "cancel_latency_ms": 5,
                    "maker_bps": spec.default_maker_bps,
                    "taker_bps": spec.default_taker_bps,
                    "cancel_ahead_ratio": 0.0,
                    "capital_usd": capital,
                    "max_pos_usd": spec.max_pos_notional_usd,
                    "max_order_usd": spec.order_notional_usd * 1.5,
                }
            )
    ablation_outs = run_replay_batch(ablation_jobs)
    by_name: dict[str, list[dict[str, Any]]] = {name: [] for name in presets}
    for (name, _), out in zip(ablation_keys, ablation_outs):
        by_name[name].append(out)
    ablation_results = {name: aggregate_day_summaries(sums, capital, n_trials=n_total_trials) for name, sums in by_name.items()}

    # Batch 2: Sealed OOS Latency Decay Curve
    lat_levels = [0, 1, 5, 10, 25, 50, 100]
    lat_jobs = []
    lat_keys = []
    for one_way_ms in lat_levels:
        for d in test_days:
            lat_keys.append((one_way_ms, d))
            lat_jobs.append(
                {
                    "hft_cli_bin": hft_cli_bin,
                    "tape_path": tapes[d],
                    "strategy_cfg": selected_ml_cfg,
                    "tmp_dir": tmp_dir,
                    "tag": f"{pair_key}_lat{one_way_ms}_{d}",
                    "model_json": model_path,
                    "feed_latency_ms": one_way_ms,
                    "order_latency_ms": one_way_ms,
                    "cancel_latency_ms": one_way_ms,
                    "maker_bps": spec.default_maker_bps,
                    "taker_bps": spec.default_taker_bps,
                    "cancel_ahead_ratio": 0.0,
                    "capital_usd": capital,
                    "max_pos_usd": spec.max_pos_notional_usd,
                    "max_order_usd": spec.order_notional_usd * 1.5,
                }
            )
    lat_outs = run_replay_batch(lat_jobs)
    lat_by_ms: dict[int, list[dict[str, Any]]] = {ms: [] for ms in lat_levels}
    for (ms, _), out in zip(lat_keys, lat_outs):
        lat_by_ms[ms].append(out)
    latency_curve = []
    for ms in lat_levels:
        agg = aggregate_day_summaries(lat_by_ms[ms], capital, n_trials=n_total_trials)
        latency_curve.append(
            {
                "one_way_ms": ms,
                "round_trip_ms": ms * 2,
                "net_pnl_usd": agg["net_pnl_usd"],
                "fills_total": agg["fills_total"],
                "cancel_race_fills": agg["cancel_race_fills"],
                "mean_net_markout_2s_bps": agg["mean_net_markout_2s_bps"],
                "sharpe_ann_1min": agg["sharpe_ann_1min"],
            }
        )

    # Batch 3: Sealed OOS Fee & Queue Stress Matrix
    stress_specs = [
        ("zero_maker_0bp", 0.0, 4.0, "pessimistic_q0", 0.0),
        ("zero_maker_0bp", 0.0, 4.0, "neutral_q50", 0.5),
        ("stress_1bp", 1.0, 4.5, "pessimistic_q0", 0.0),
        ("stress_1bp", 1.0, 4.5, "neutral_q50", 0.5),
        ("vip0_2bp", 2.0, 5.5, "pessimistic_q0", 0.0),
        ("vip0_2bp", 2.0, 5.5, "neutral_q50", 0.5),
    ]
    stress_jobs = []
    stress_keys = []
    for fee_label, mk_bps, tk_bps, q_label, q_ratio in stress_specs:
        for d in test_days:
            stress_keys.append((fee_label, q_label))
            stress_jobs.append(
                {
                    "hft_cli_bin": hft_cli_bin,
                    "tape_path": tapes[d],
                    "strategy_cfg": {**selected_ml_cfg, "maker_fee_bps": mk_bps, "taker_fee_bps": tk_bps},
                    "tmp_dir": tmp_dir,
                    "tag": f"{pair_key}_{fee_label}_{q_label}_{d}",
                    "model_json": model_path,
                    "feed_latency_ms": 5,
                    "order_latency_ms": 5,
                    "cancel_latency_ms": 5,
                    "maker_bps": mk_bps,
                    "taker_bps": tk_bps,
                    "cancel_ahead_ratio": q_ratio,
                    "capital_usd": capital,
                    "max_pos_usd": spec.max_pos_notional_usd,
                    "max_order_usd": spec.order_notional_usd * 1.5,
                }
            )
    stress_outs = run_replay_batch(stress_jobs)
    stress_grouped: dict[tuple[str, str], list[dict[str, Any]]] = {(f, q): [] for f, _, _, q, _ in stress_specs}
    for key, out in zip(stress_keys, stress_outs):
        stress_grouped[key].append(out)
    stress_matrix = []
    for fee_label, mk_bps, tk_bps, q_label, q_ratio in stress_specs:
        agg = aggregate_day_summaries(stress_grouped[(fee_label, q_label)], capital, n_trials=n_total_trials)
        stress_matrix.append(
            {
                "fee_regime": fee_label,
                "queue_regime": q_label,
                "maker_bps": mk_bps,
                "taker_bps": tk_bps,
                "cancel_ahead_ratio": q_ratio,
                "net_pnl_usd": agg["net_pnl_usd"],
                "total_fees_usd": agg["total_fees_usd"],
                "fills_total": agg["fills_total"],
                "sharpe_ann_1min": agg["sharpe_ann_1min"],
            }
        )

    plot_pair_results(pair_key, ablation_results, latency_curve, report_dir / f"{pair_key}_oos_charts.png")

    result = {
        "pair": pair_key,
        "source": spec.source,
        "target_symbol": spec.target_symbol,
        "leader_symbol": spec.leader_symbol,
        "train_days": train_days,
        "val_days": val_days,
        "test_days": test_days,
        "ml_training": {
            "selected_kind": train_res.selected_kind,
            "val_ic": train_res.val_ic,
            "val_r2": train_res.val_r2,
            "toxic_separation": train_res.toxic_val_auc_proxy,
        },
        "validation_trials": val_trials,
        "selected_params": selected_ml_cfg,
        "oos_ablation": ablation_results,
        "oos_latency_decay": latency_curve,
        "oos_fee_queue_stress": stress_matrix,
    }
    (report_dir / f"{pair_key}_results.json").write_text(json.dumps(result, indent=2))
    return result


def plot_pair_results(pair_key: str, ablation: dict[str, Any], latency_curve: list[dict[str, Any]], out_png: Path) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(13, 5))

    ax = axes[0]
    for name in ["naive_mm", "ofi_taker", "hawkes_hybrid_parametric", "hawkes_hybrid_ml", "hawkes_hybrid_ml_taker"]:
        if name in ablation:
            eq = ablation[name]["equity_curve_usd"]
            ax.plot(eq, label=f"{name} (${ablation[name]['net_pnl_usd']:+.1f})", linewidth=1.6)
    ax.axhline(25_000.0, color="gray", linestyle="--", linewidth=0.8)
    ax.set_title(f"{pair_key.upper()} Sealed OOS Equity Curves (5ms 1-way / 10ms RTT)")
    ax.set_xlabel("Out-of-Sample Minutes")
    ax.set_ylabel("Equity (USD)")
    ax.legend(fontsize=8)
    ax.grid(alpha=0.25)

    ax2 = axes[1]
    rtts = [x["round_trip_ms"] for x in latency_curve]
    pnls = [x["net_pnl_usd"] for x in latency_curve]
    ax2.plot(rtts, pnls, marker="o", linewidth=2.0, color="#1f77b4")
    ax2.axhline(0.0, color="red", linestyle="--", linewidth=0.9)
    ax2.set_title(f"{pair_key.upper()} Latency Decay Curve (Sealed OOS)")
    ax2.set_xlabel("Round-Trip Latency (ms)")
    ax2.set_ylabel("Net OOS P&L (USD)")
    ax2.grid(alpha=0.25)

    plt.tight_layout()
    fig.savefig(out_png, dpi=150)
    plt.close(fig)
