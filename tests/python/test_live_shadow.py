"""Offline unit tests for live_shadow feature/model evaluation state (no network)."""

from __future__ import annotations

import json
from pathlib import Path

from isonade.live_shadow import LiveShadowState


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
