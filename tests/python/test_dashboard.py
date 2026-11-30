"""Tests for the read-only local live paper dashboard."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from isonade.dashboard import TelemetrySampler, build_dashboard_payload, make_handler


def test_build_dashboard_payload_stitches_sessions_and_samples(tmp_path: Path) -> None:
    live_dir = tmp_path / "live"
    live_dir.mkdir(parents=True)
    proofs_dir = tmp_path / "proofs"
    (proofs_dir / "results").mkdir(parents=True)

    now_s = 1_796_050_000.0
    status = {
        "target_symbol": "ETHUSDC",
        "leader_symbol": "ETHUSDT",
        "spot_symbol": "ETHUSDT",
        "paper_engine": "rust_hft_cli",
        "model_loaded": True,
        "strategy_loaded": True,
        "simulated_rtt_ms": 10,
        "events_processed": 5000,
        "spot_events_processed": 80,
        "reconnects": 0,
        "shadow_quotes_evaluated": 4990,
        "toxic_shield_triggers": 1200,
        "uptime_sec": 30.0,
        "feed_clock_skew_plus_net_p50_ms": 45.0,
        "proc_p50_us": 62.0,
        "proc_p99_us": 210.0,
        "updated_utc": "2026-11-30T14:46:38+00:00",
        "last_shadow_decision": {
            "mid": 1650.5,
            "spread_bps": 0.06,
            "alpha_bps": 0.42,
            "toxic_prob": 0.12,
            "tox_down_prob": 0.11,
            "tox_up_prob": 0.09,
            "hawkes_imb": 0.35,
            "toxic_pull": False,
        },
        "paper": {
            "equity_usd": 25005.25,
            "initial_capital_usd": 25000.0,
            "net_pnl_usd": 5.25,
            "max_drawdown_usd": 1.1,
            "fills_total": 1,
            "maker_fills": 1,
            "taker_fills": 0,
            "cancel_race_fills": 0,
            "orders_submitted": 12,
            "cancels_sent": 10,
            "post_only_rejects": 1,
            "risk_rejects": 0,
            "gross_volume_usd": 1500.0,
            "position_qty": 0.0,
            "position_notional_usd": 0.0,
            "open_orders": 0,
            "target_bid": 1650.49,
            "target_ask": 1650.51,
            "target_mid": 1650.5,
            "leader_mid": 1652.1,
            "spread_bps": 0.06,
            "halted": False,
        },
    }
    status_path = live_dir / "ethusdc_status.json"
    status_path.write_text(json.dumps(status), encoding="utf-8")

    # Session 1 closed at +$18.70 (client_order_id 900); Session 2 reset client_order_id to 4 and made +$5.25
    fills = [
        {
            "ts_ms": 1_796_049_000_000,
            "client_order_id": 900,
            "side": "Buy",
            "price_usd": 1645.0,
            "qty": 0.91,
            "notional_usd": 1496.95,
            "fee_usd": 0.0,
            "is_maker": True,
            "during_cancel_race": False,
            "position_after": 0.91,
            "equity_usd": 25018.70,
            "net_pnl_usd": 18.70,
        },
        {
            "ts_ms": 1_796_050_000_000,
            "client_order_id": 4,
            "side": "Sell",
            "price_usd": 1650.5,
            "qty": 0.91,
            "notional_usd": 1501.955,
            "fee_usd": 0.0,
            "is_maker": True,
            "during_cancel_race": True,
            "position_after": 0.0,
            "equity_usd": 25005.25,
            "net_pnl_usd": 5.25,
        },
    ]
    (live_dir / "ethusdc_fills.jsonl").write_text(
        "\n".join(json.dumps(f) for f in fills) + "\n", encoding="utf-8"
    )
    (proofs_dir / "results" / "ethusdc_results.json").write_text(
        json.dumps(
            {
                "oos_ablation": {
                    "hawkes_hybrid_ml": {
                        "net_pnl_usd": 32.95,
                        "sharpe_ann_1min": 17.59,
                        "max_drawdown_usd": 7.03,
                        "fills_total": 92,
                        "mean_net_markout_2s_bps": 0.323,
                    }
                },
                "oos_fee_queue_stress": [
                    {
                        "fee_regime": "vip0_2bp",
                        "queue_regime": "pessimistic_q0",
                        "net_pnl_usd": 12.99,
                        "sharpe_ann_1min": 5.11,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    sampler = TelemetrySampler(
        status_path=status_path,
        history_path=live_dir / "ethusdc_telemetry_history.jsonl",
    )
    pt1 = sampler.sample_once()
    assert pt1 is not None
    assert sampler.sample_once() is None  # identical signature deduplicated

    payload = build_dashboard_payload(
        target_symbol="ethusdc",
        live_dir=live_dir,
        proofs_dir=proofs_dir,
        sampler=sampler,
        now_sec=now_s,
    )
    assert payload["paper"]["cumulative_net_pnl_usd"] == 18.70 + 5.25
    assert payload["all_sessions"]["sessions_with_fills"] == 2
    assert payload["all_sessions"]["cancel_race_fills"] == 1
    assert payload["oos_benchmark"]["vip0_net_pnl_usd"] == 12.99
    assert len(payload["telemetry_series"]) == 1


def test_dashboard_http_endpoints_serve_html_and_json(tmp_path: Path) -> None:
    live_dir = tmp_path / "live"
    live_dir.mkdir(parents=True)
    sampler = TelemetrySampler(
        status_path=live_dir / "ethusdc_status.json",
        history_path=live_dir / "ethusdc_telemetry_history.jsonl",
    )
    handler = make_handler("ethusdc", live_dir, tmp_path / "proofs", sampler)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        time.sleep(0.05)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2.0) as r:
            html = r.read().decode("utf-8")
            assert r.status == 200
            assert "<title>Isonade Live Paper Monitor</title>" in html
            assert 'role="group" aria-label="Market price time range"' in html
            assert 'role="region" aria-labelledby="fillsTitle" tabindex="0"' in html

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/dashboard", timeout=2.0) as r:
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 200
            assert body["target_symbol"] == "ETHUSDC"
            assert body["health"] == "offline"

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2.0) as r:
            assert json.loads(r.read().decode("utf-8"))["ok"] is True

        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/missing", timeout=2.0)
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as err:
            assert err.code == 404
    finally:
        server.shutdown()
        server.server_close()
