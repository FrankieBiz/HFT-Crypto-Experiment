"""Offline localhost Ollama quantitative strategy auditor (never in hot path)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import requests


def audit_results_with_ollama(
    summary: dict[str, Any],
    model: str = "qwen2.5-coder:14b",
    base_url: str = "http://127.0.0.1:11434",
    timeout: int = 90,
) -> str:
    compact = {
        "pair": summary["pair"],
        "ml_training": summary["ml_training"],
        "oos_ablation": {
            k: {
                key: v[key]
                for key in [
                    "net_pnl_usd",
                    "gross_pnl_usd",
                    "total_fees_usd",
                    "fills_total",
                    "trades_per_hour",
                    "sharpe_ann_1min",
                    "deflated_sharpe_prob",
                    "max_drawdown_usd",
                    "mean_spread_capture_bps",
                    "mean_adverse_2s_bps",
                    "mean_net_markout_2s_bps",
                    "cancel_race_fills",
                    "mbb_15m",
                ]
            }
            for k, v in summary["oos_ablation"].items()
        },
        "oos_latency_decay": summary["oos_latency_decay"],
        "oos_fee_queue_stress": summary["oos_fee_queue_stress"],
    }
    prompt = (
        "You are a skeptical head of quantitative microstructure research auditing an out-of-sample HFT backtest.\n"
        "Analyze the JSON below strictly from the numbers provided. Be concise, technical, and honest:\n"
        "1. Compare Naive MM vs Naive OFI Taker vs Hawkes Hybrid (Parametric & ML).\n"
        "2. Inspect Spread Capture vs 2s Adverse Selection & Cancel-Race fills.\n"
        "3. State the exact latency break-even threshold and fee sensitivity.\n"
        "4. Flag any fragility, overfitting risk, or operational gaps before paper/live deployment.\n\n"
        f"```json\n{json.dumps(compact, indent=2)}\n```"
    )
    resp = requests.post(
        f"{base_url}/api/generate",
        json={"model": model, "prompt": prompt, "stream": False},
        timeout=timeout,
    )
    resp.raise_for_status()
    return str(resp.json().get("response", "")).strip()


def main(results_json: Path, out_md: Path, model: str = "qwen2.5-coder:14b") -> None:
    data = json.loads(results_json.read_text())
    review = audit_results_with_ollama(data, model=model)
    out_md.write_text(f"# Local Ollama Research Audit ({model})\n\n{review}\n")
