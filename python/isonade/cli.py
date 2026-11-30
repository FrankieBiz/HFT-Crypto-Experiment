"""End-to-end CLI orchestrator for multi-pair Binance Vision HFT backtesting & reporting."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

from .evaluate import generate_pair_study
from .ollama_audit import audit_results_with_ollama

DEFAULT_TRAIN_DAYS = ["2024-03-24", "2024-03-25", "2024-03-26"]
DEFAULT_VAL_DAYS = ["2024-03-27"]
DEFAULT_TEST_DAYS = ["2024-03-28", "2024-03-29", "2024-03-30"]
BYBIT_LAST_WEEK_TRAIN = ["2026-11-22", "2026-11-23", "2026-11-24"]
BYBIT_LAST_WEEK_VAL = ["2026-11-25"]
BYBIT_LAST_WEEK_TEST = ["2026-11-26", "2026-11-27", "2026-11-28"]


def render_markdown_report(pair_results: list[dict[str, Any]], ollama_notes: dict[str, str], bench_stats: dict[str, Any]) -> str:
    first = pair_results[0] if pair_results else {}
    tr_days = first.get("train_days", [])
    va_days = first.get("val_days", [])
    te_days = first.get("test_days", [])
    src_kind = first.get("source", "binance_bookticker")
    data_desc = (
        "Bybit 200-level L2 order book (`ob200`) + Bybit `trades` led by Binance Futures & Spot `aggTrades`"
        if src_kind == "bybit_ob200"
        else "Real millisecond `bookTicker` + `aggTrades` (USD-M Futures + Spot `aggTrades` lead streams) from `data.binance.vision`, SHA-256 checksum verified"
    )
    split_desc = (
        f"Train `{tr_days[0]}..{tr_days[-1]}` -> Validation `{','.join(va_days)}` -> **Sealed OOS Test `{te_days[0]}..{te_days[-1]}`**"
        if tr_days and va_days and te_days
        else "Chronological Train -> Validation -> Sealed Test"
    )
    lines: list[str] = [
        "# Isonade Institutional HFT Backtest Report",
        "",
        "## Architecture & Methodology",
        "- **Core Engine:** Compiled Rust (`hft_core` + `hft_cli`) discrete-event simulator with fixed-point `1e-8` accounting and exact `i128` P&L/fee math.",
        f"- **Data Source:** {data_desc}.",
        "- **Strategy:** `HawkesHybrid` — Dynamic Cross-Asset Basis Lead-Lag + O(1) Bi-Directional Hawkes Toxicity Shield + Causal ML Meta-Predictor (`Ridge`/`MLP`/`GBDT` + Toxicity Logistic Hazard) + Avellaneda-Stoikov Inventory Skew.",
        "- **Execution Realism:** Separate `feed_latency_ms`, `order_latency_ms`, `cancel_latency_ms`, full cancel-fill race exposure during in-flight cancels, Post-Only (`GTX`) cross rejection, and strictly pessimistic L1 queue-ahead depletion (`cancel_ahead_ratio = 0.0` by default; `aggTrades` only).",
        f"- **Split Discipline:** {split_desc}.",
        "",
    ]

    if bench_stats:
        lines.extend(
            [
                "## Engine Compute Benchmark (Core Ultra 9 386H)",
                f"- **Throughput:** `{bench_stats.get('ticks_per_sec', 0):,.0f}` ticks/sec (`{bench_stats.get('total_ticks', 0):,}` ticks in `{bench_stats.get('wall_ms', 0):.1f} ms`)",
                f"- **In-Loop Strategy + ML Inference Latency:** avg `{bench_stats.get('avg_strategy_latency_ns', 0):.0f} ns` (`{bench_stats.get('avg_strategy_latency_ns', 0)/1000:.2f} µs`), p99 `{bench_stats.get('p99_strategy_latency_ns', 0):,} ns` (`{bench_stats.get('p99_strategy_latency_ns', 0)/1000:.2f} µs`)",
                "",
            ]
        )

    for res in pair_results:
        pair = res["pair"].upper()
        ml = res["ml_training"]
        lines.extend(
            [
                f"## Pair: {res['target_symbol']} (Leader: {res['leader_symbol']})",
                f"- **Selected Causal ML Model:** `{ml['selected_kind']}` | Val IC: `{ml['val_ic'][ml['selected_kind']]:.4f}` | Val R²: `{ml['val_r2'][ml['selected_kind']]:.5f}` | Toxic Separation: `{ml['toxic_separation']:.4f}`",
                "",
                "### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)",
                "",
                "| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for strat_name in ["naive_mm", "ofi_taker", "hawkes_hybrid_parametric", "hawkes_hybrid_ml", "hawkes_hybrid_ml_taker"]:
            if strat_name not in res["oos_ablation"]:
                continue
            s = res["oos_ablation"][strat_name]
            lines.append(
                f"| `{strat_name}` | {s['net_pnl_usd']:+.2f} | {s['gross_pnl_usd']:+.2f} | {s['total_fees_usd']:.2f} | "
                f"{s['fills_total']:,} | {s['trades_per_hour']:.1f} | {s['sharpe_ann_1min']:.2f} | {s['deflated_sharpe_prob']:.3f} | "
                f"{s['max_drawdown_usd']:.2f} | {s['mean_spread_capture_bps']:+.3f} | {s['mean_adverse_2s_bps']:+.3f} | "
                f"{s['mean_net_markout_2s_bps']:+.3f} | {s['cancel_race_fills']:,} | {s['mbb_15m']['p05']:+.4f} |"
            )

        lines.extend(
            [
                "",
                "### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)",
                "",
                "| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |",
                "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in res["oos_latency_decay"]:
            lines.append(
                f"| {row['one_way_ms']} | {row['round_trip_ms']} | {row['net_pnl_usd']:+.2f} | "
                f"{row['fills_total']:,} | {row['cancel_race_fills']:,} | {row['mean_net_markout_2s_bps']:+.3f} | {row['sharpe_ann_1min']:.2f} |"
            )

        lines.extend(
            [
                "",
                "### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)",
                "",
                "| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |",
                "| --- | --- | --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in res["oos_fee_queue_stress"]:
            lines.append(
                f"| `{row['fee_regime']}` | `{row['queue_regime']}` | {row['maker_bps']:.1f} / {row['taker_bps']:.1f} | "
                f"{row['net_pnl_usd']:+.2f} | {row['total_fees_usd']:.2f} | {row['fills_total']:,} | {row['sharpe_ann_1min']:.2f} |"
            )

        if res["pair"] in ollama_notes:
            lines.extend(["", f"### Local Ollama Skeptical Audit ({pair})", "", ollama_notes[res["pair"]]])
        lines.append("")

    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Isonade Institutional HFT Study Runner")
    parser.add_argument("--pairs", nargs="+", default=["solusdc", "ethusdc", "btcusdc"])
    parser.add_argument("--preset", choices=["binance", "bybit_last_week", "custom"], default="custom")
    parser.add_argument("--train-days", nargs="+", default=DEFAULT_TRAIN_DAYS)
    parser.add_argument("--val-days", nargs="+", default=DEFAULT_VAL_DAYS)
    parser.add_argument("--test-days", nargs="+", default=DEFAULT_TEST_DAYS)
    parser.add_argument("--work-dir", type=Path, default=Path(".research-output"))
    parser.add_argument("--hft-cli", type=Path, default=Path("target/release/hft_cli"))
    parser.add_argument("--no-spot", action="store_true")
    parser.add_argument("--ollama-model", default="")
    parser.add_argument("--report-name", default="BACKTEST_REPORT.md")
    args = parser.parse_args()

    if args.preset == "bybit_last_week":
        args.train_days = BYBIT_LAST_WEEK_TRAIN
        args.val_days = BYBIT_LAST_WEEK_VAL
        args.test_days = BYBIT_LAST_WEEK_TEST
        if args.pairs == ["solusdc", "ethusdc", "btcusdc"]:
            args.pairs = ["bybit_solusdt", "bybit_ethusdt", "bybit_btcusdt"]
    elif args.preset == "binance":
        args.train_days = DEFAULT_TRAIN_DAYS
        args.val_days = DEFAULT_VAL_DAYS
        args.test_days = DEFAULT_TEST_DAYS

    results = []
    ollama_notes = {}
    bench_stats = {}

    for idx, pair_key in enumerate(args.pairs):
        res = generate_pair_study(
            pair_key=pair_key,
            train_days=args.train_days,
            val_days=args.val_days,
            test_days=args.test_days,
            work_dir=args.work_dir,
            hft_cli_bin=args.hft_cli,
            include_spot=not args.no_spot,
        )
        results.append(res)

        if idx == 0:
            tape_sample = args.work_dir / "data" / "tapes" / f"{pair_key}-{args.test_days[0]}.htick"
            strat_sample = args.work_dir / "tmp" / pair_key / f"{pair_key}_hawkes_hybrid_ml_{args.test_days[0]}.strategy.json"
            model_sample = args.work_dir / "models" / pair_key / "model.json"
            if tape_sample.exists() and strat_sample.exists():
                b_res = subprocess.run(
                    [
                        str(args.hft_cli),
                        "bench",
                        "--tape",
                        str(tape_sample),
                        "--strategy-json",
                        str(strat_sample),
                        "--model-json",
                        str(model_sample),
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                bench_stats = json.loads(b_res.stdout)

        if args.ollama_model:
            try:
                ollama_notes[pair_key] = audit_results_with_ollama(res, model=args.ollama_model)
            except Exception as exc:
                ollama_notes[pair_key] = f"_Ollama audit unavailable: {exc}_"

    report_dir = args.work_dir / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    md = render_markdown_report(results, ollama_notes, bench_stats)
    (report_dir / args.report_name).write_text(md)
    stem = Path(args.report_name).stem
    (report_dir / f"{stem}_summary.json").write_text(json.dumps({"bench": bench_stats, "pairs": results}, indent=2))
    print(md)


if __name__ == "__main__":
    main()
