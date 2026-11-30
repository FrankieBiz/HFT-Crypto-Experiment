"""Offline unit tests for live_shadow feature/model evaluation and Rust paper bridge (no network)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from isonade.live_shadow import LiveShadowState, RustLivePaperBridge, resolve_pair_spec


def test_live_shadow_state_updates_and_evaluates_offline() -> None:
    model_bundle = {
        "scaler_mean": [0.0] * 20,
        "scaler_std": [1.0] * 20,
        "fair_model": {"kind": "linear", "intercept": 0.1, "weights": [0.5] + [0.0] * 19},
        "toxic_model": {"kind": "linear", "intercept": -1.0, "weights": [0.0] * 20},
    }
    st = LiveShadowState(model_bundle=model_bundle)
    st.on_book(False, 100.0, 5.0, 100.1, 5.0, 1000)
    st.on_book(True, 100.0, 2.0, 100.2, 2.0, 1001)
    assert st.shadow_decision(1002) is not None

    # Leader jumps +20 bps while target lags -> positive alpha_bps and toxic pull check
    st.on_book(False, 100.25, 10.0, 100.35, 1.0, 1010)
    st.on_trade(False, 100.35, 50.0, False, 1011)
    st.on_trade(False, 100.35, 25.0, False, 1011, is_spot=True)
    assert st.has_spot_basis is True
    dec = st.shadow_decision(1012)
    assert dec is not None
    assert dec["alpha_bps"] > 0.0
    assert dec["toxic_pull"] is True
    assert json.loads(json.dumps(dec))["toxic_pull"] is True


def test_live_shadow_parametric_mode_is_json_serializable() -> None:
    st = LiveShadowState(model_bundle=None)
    st.on_book(False, 100.0, 5.0, 100.1, 5.0, 1000)
    st.on_book(True, 100.0, 2.0, 100.2, 2.0, 1001)
    dec = st.shadow_decision(1002)
    assert dec is not None
    assert type(dec["toxic_pull"]) is bool
    assert type(dec["alpha_bps"]) is float
    encoded = json.dumps(dec)
    assert "toxic_pull" in encoded


def test_rust_live_paper_bridge_tracks_fills_and_pnl(tmp_path: Path) -> None:
    hft_cli = Path("target/release/hft_cli")
    assert hft_cli.exists(), "Build release binary first with cargo build --release"

    strat_cfg = {
        "strategy_kind": "naive_mm",
        "order_notional_usd": 200.0,
        "half_spread_bps": 10.0,
        "gamma_bps": 0.0,
        "max_pos_notional_usd": 1000.0,
        "reprice_ticks": 1,
        "min_quote_life_ms": 0,
    }
    strat_path = tmp_path / "naive.strategy.json"
    strat_path.write_text(json.dumps(strat_cfg))
    fills_path = tmp_path / "solusdc_fills.jsonl"
    status_path = tmp_path / "solusdc_status.json"

    async def _run() -> tuple[dict, list[dict]]:
        bridge = RustLivePaperBridge(
            hft_cli_bin=hft_cli,
            spec=resolve_pair_spec("solusdc"),
            strategy_path=strat_path,
            model_path=None,
            feed_latency_ms=0,
            order_latency_ms=2,
            cancel_latency_ms=2,
            capital_usd=10000.0,
            snapshot_interval_ms=10,
            fills_log_path=fills_path,
            status_path=status_path,
        )
        await bridge.start()
        events = [
            {"type": "book", "stream": "leader", "ts_engine_ms": 1000, "bid": "100.00", "bid_qty": "10.0", "ask": "100.20", "ask_qty": "10.0"},
            {"type": "book", "stream": "target", "ts_engine_ms": 1000, "bid": "100.00", "bid_qty": "1.0", "ask": "100.20", "ask_qty": "1.0"},
            # Seller hits strictly through resting bid @ 99.999 -> fills 2.0 buy; ask stays resting @ 100.201
            {"type": "trade", "stream": "target", "ts_engine_ms": 1020, "price": "99.95", "qty": "4.0", "is_buyer_maker": True},
            # Target bid rises to 100.15 (< 100.201 ask) -> ask remains open, unrealized P&L = +2.0 * (100.15 - 99.999) > 0
            {"type": "book", "stream": "target", "ts_engine_ms": 1040, "bid": "100.15", "bid_qty": "5.0", "ask": "100.35", "ask_qty": "5.0"},
            {"type": "snapshot"},
        ]
        for ev in events:
            await bridge.send(ev, flush=True)
        snap = await bridge.close()
        return snap or {}, list(bridge.recent_fills)

    snap, fills = asyncio.run(_run())
    assert snap["fills_total"] == 1
    assert abs(snap["position_qty"] - 1.99) < 1e-6
    assert snap["net_pnl_usd"] > 0.25
    assert len(fills) == 1
    assert fills_path.exists()
    assert status_path.exists()
    persisted = json.loads(status_path.read_text())
    assert persisted["paper"]["fills_total"] == 1
