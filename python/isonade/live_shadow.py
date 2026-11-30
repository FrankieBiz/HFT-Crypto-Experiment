"""Read-only public Binance Futures WebSocket shadow-paper engine (no API keys, no live orders)."""

from __future__ import annotations

import asyncio
import json
import math
import time
from pathlib import Path
from typing import Any

import numpy as np


def _eval_model(bundle: dict[str, Any], raw_feat: np.ndarray) -> tuple[float, float]:
    mean = np.asarray(bundle["scaler_mean"], dtype=float)
    std = np.asarray(bundle["scaler_std"], dtype=float)
    x = np.clip((raw_feat - mean) / np.where(std > 1e-12, std, 1.0), -8.0, 8.0)

    def predict_one(spec: dict[str, Any]) -> float:
        kind = spec["kind"]
        if kind == "linear":
            return float(spec["intercept"]) + float(np.dot(spec["weights"], x))
        if kind == "mlp":
            cur = x
            for layer in spec["layers"]:
                w = np.asarray(layer["weights"], dtype=float).reshape((layer["out_dim"], layer["in_dim"]))
                b = np.asarray(layer["bias"], dtype=float)
                z = w @ cur + b
                act = layer["activation"]
                if act == "relu":
                    cur = np.maximum(z, 0.0)
                elif act == "tanh":
                    cur = np.tanh(z)
                else:
                    cur = z
            return float(cur[0])
        if kind == "gbdt":
            s = float(spec["base_score"])
            lr = float(spec["learning_rate"])
            for tree in spec["trees"]:
                nodes = tree["nodes"]
                idx = 0
                while idx < len(nodes):
                    n = nodes[idx]
                    if n["feature"] < 0:
                        s += lr * float(n["value"])
                        break
                    idx = n["left"] if x[n["feature"]] <= n["threshold"] else n["right"]
            return s
        raise ValueError(f"unsupported model kind: {kind}")

    fair = predict_one(bundle["fair_model"])
    tox_prob = 0.0
    if bundle.get("toxic_model") is not None:
        logit = max(-20.0, min(20.0, predict_one(bundle["toxic_model"])))
        tox_prob = 1.0 / (1.0 + math.exp(-logit))
    return fair, tox_prob


class LiveShadowState:
    """Pure in-memory 20-feature Hawkes + cross-asset shadow quote tracker."""

    def __init__(self, model_bundle: dict[str, Any] | None = None) -> None:
        self.model = model_bundle
        self.t_bid = self.t_ask = self.t_bq = self.t_aq = 0.0
        self.l_bid = self.l_ask = self.l_bq = self.l_aq = 0.0
        self.t_prev = None
        self.l_prev = None
        self.t_ofi_f = self.t_ofi_s = 0.0
        self.l_ofi_f = self.l_ofi_s = 0.0
        self.t_depth = self.l_depth = 1.0
        self.t_ema_100 = self.t_ema_500 = 0.0
        self.l_ema_100 = self.l_ema_500 = self.l_ema_2s = 0.0
        self.t_last_ms = self.l_last_ms = 0
        self.basis_slow = 0.0
        self.has_basis = False
        self.last_basis_ms = 0
        self.hb_f = self.hs_f = self.hb_s = self.hs_s = 0.0
        self.last_hawkes_ms = 0
        self.ewma_var = 0.25
        self.prev_l_mid = 0.0
        self.last_vol_ms = 0
        self.shadow_quotes = 0
        self.toxic_pulls = 0

    @staticmethod
    def _decay(val: float, dt_ms: int, tau_ms: float) -> float:
        if dt_ms <= 0:
            return val
        if dt_ms > tau_ms * 25.0:
            return 0.0
        return val * math.exp(-dt_ms / tau_ms)

    def on_book(self, is_target: bool, bid: float, bq: float, ask: float, aq: float, ts_ms: int) -> None:
        if bid <= 0 or ask <= bid or bq <= 0 or aq <= 0:
            return
        mid = 0.5 * (bid + ask)
        avg_d = max(1e-6, 0.5 * (bq + aq))
        if is_target:
            self.t_bid, self.t_bq, self.t_ask, self.t_aq = bid, bq, ask, aq
            if self.t_prev is None:
                self.t_prev = (bid, bq, ask, aq)
                self.t_depth = avg_d
                self.t_ema_100 = self.t_ema_500 = mid
                self.t_last_ms = ts_ms
            else:
                pb, pbq, pa, paq = self.t_prev
                e = (bq if bid >= pb else 0.0) - (pbq if bid <= pb else 0.0) - (aq if ask <= pa else 0.0) + (paq if ask >= pa else 0.0)
                dt = max(0, ts_ms - self.t_last_ms)
                self.t_ofi_f = self._decay(self.t_ofi_f, dt, 100.0) + e
                self.t_ofi_s = self._decay(self.t_ofi_s, dt, 1000.0) + e
                ad = 1.0 - min(0.99, math.exp(-dt / 2000.0))
                self.t_depth = (1.0 - ad) * self.t_depth + ad * avg_d
                if dt > 0:
                    self.t_ema_100 += (1.0 - math.exp(-dt / 100.0)) * (mid - self.t_ema_100)
                    self.t_ema_500 += (1.0 - math.exp(-dt / 500.0)) * (mid - self.t_ema_500)
                self.t_prev = (bid, bq, ask, aq)
                self.t_last_ms = ts_ms
        else:
            self.l_bid, self.l_bq, self.l_ask, self.l_aq = bid, bq, ask, aq
            if self.l_prev is None:
                self.l_prev = (bid, bq, ask, aq)
                self.l_depth = avg_d
                self.l_ema_100 = self.l_ema_500 = self.l_ema_2s = mid
                self.l_last_ms = ts_ms
                self.prev_l_mid = mid
                self.last_vol_ms = ts_ms
            else:
                pb, pbq, pa, paq = self.l_prev
                e = (bq if bid >= pb else 0.0) - (pbq if bid <= pb else 0.0) - (aq if ask <= pa else 0.0) + (paq if ask >= pa else 0.0)
                dt = max(0, ts_ms - self.l_last_ms)
                self.l_ofi_f = self._decay(self.l_ofi_f, dt, 100.0) + e
                self.l_ofi_s = self._decay(self.l_ofi_s, dt, 1000.0) + e
                ad = 1.0 - min(0.99, math.exp(-dt / 2000.0))
                self.l_depth = (1.0 - ad) * self.l_depth + ad * avg_d
                if dt > 0:
                    self.l_ema_100 += (1.0 - math.exp(-dt / 100.0)) * (mid - self.l_ema_100)
                    self.l_ema_500 += (1.0 - math.exp(-dt / 500.0)) * (mid - self.l_ema_500)
                    self.l_ema_2s += (1.0 - math.exp(-dt / 2000.0)) * (mid - self.l_ema_2s)
                    ret_bps = ((mid - self.prev_l_mid) / self.prev_l_mid) * 1e4
                    av = 1.0 - math.exp(-dt / 5000.0)
                    self.ewma_var = (1.0 - av) * self.ewma_var + av * min(400.0, ret_bps * ret_bps)
                    self.prev_l_mid = mid
                    self.last_vol_ms = ts_ms
                self.l_prev = (bid, bq, ask, aq)
                self.l_last_ms = ts_ms

        if self.t_bid > 0 and self.l_bid > 0:
            t_mid = 0.5 * (self.t_bid + self.t_ask)
            l_mid = 0.5 * (self.l_bid + self.l_ask)
            log_b = math.log(t_mid / l_mid)
            if not self.has_basis:
                self.basis_slow = log_b
                self.has_basis = True
                self.last_basis_ms = ts_ms
            else:
                dt = max(0, ts_ms - self.last_basis_ms)
                if dt > 0:
                    a = 1.0 - math.exp(-dt / 30000.0)
                    self.basis_slow += a * (log_b - self.basis_slow)
                    self.last_basis_ms = ts_ms

    def on_trade(self, is_target: bool, price: float, qty: float, is_buyer_maker: bool, ts_ms: int) -> None:
        if self.last_hawkes_ms > 0 and ts_ms >= self.last_hawkes_ms:
            dt = ts_ms - self.last_hawkes_ms
            self.hb_f = self._decay(self.hb_f, dt, 100.0)
            self.hs_f = self._decay(self.hs_f, dt, 100.0)
            self.hb_s = self._decay(self.hb_s, dt, 1000.0)
            self.hs_s = self._decay(self.hs_s, dt, 1000.0)
        self.last_hawkes_ms = max(self.last_hawkes_ms, ts_ms)
        usd = max(1.0, price * qty)
        w = max(0.15, min(4.0, math.log(1.0 + usd / 500.0))) * (1.1 if is_target else 1.0)
        if is_buyer_maker:
            self.hs_f += w
            self.hs_s += w
        else:
            self.hb_f += w
            self.hb_s += w

    def shadow_decision(self, now_ms: int) -> dict[str, Any] | None:
        if not self.has_basis or self.t_bid <= 0 or self.l_bid <= 0:
            return None
        t_mid = 0.5 * (self.t_bid + self.t_ask)
        l_mid = 0.5 * (self.l_bid + self.l_ask)
        t_micro = (self.t_bid * self.t_aq + self.t_ask * self.t_bq) / (self.t_bq + self.t_aq)
        l_micro = (self.l_bid * self.l_aq + self.l_ask * self.l_bq) / (self.l_bq + self.l_aq)
        dt_h = max(0, now_ms - self.last_hawkes_ms)
        hb_f = self._decay(self.hb_f, dt_h, 100.0)
        hs_f = self._decay(self.hs_f, dt_h, 100.0)
        hb_s = self._decay(self.hb_s, dt_h, 1000.0)
        hs_s = self._decay(self.hs_s, dt_h, 1000.0)

        feat = np.array(
            [
                ((l_mid * math.exp(self.basis_slow) - t_mid) / t_mid) * 1e4,
                ((l_micro - l_mid) / l_mid) * 1e4,
                ((t_micro - t_mid) / t_mid) * 1e4,
                (self.l_bq - self.l_aq) / (self.l_bq + self.l_aq),
                (self.t_bq - self.t_aq) / (self.t_bq + self.t_aq),
                self._decay(self.l_ofi_f, max(0, now_ms - self.l_last_ms), 100.0) / self.l_depth,
                self._decay(self.l_ofi_s, max(0, now_ms - self.l_last_ms), 1000.0) / self.l_depth,
                self._decay(self.t_ofi_f, max(0, now_ms - self.t_last_ms), 100.0) / self.t_depth,
                self._decay(self.t_ofi_s, max(0, now_ms - self.t_last_ms), 1000.0) / self.t_depth,
                ((l_mid - self.l_ema_100) / l_mid) * 1e4,
                ((l_mid - self.l_ema_500) / l_mid) * 1e4,
                ((l_mid - self.l_ema_2s) / l_mid) * 1e4,
                ((t_mid - self.t_ema_100) / t_mid) * 1e4,
                ((t_mid - self.t_ema_500) / t_mid) * 1e4,
                (hb_f - hs_f) / (hb_f + hs_f + 1e-6),
                (hb_s - hs_s) / (hb_s + hs_s + 1e-6),
                math.log(1.0 + hb_f + hs_f),
                ((self.t_ask - self.t_bid) / t_mid) * 1e4,
                0.0,
                math.sqrt(max(1e-6, self.ewma_var)),
            ],
            dtype=float,
        )
        if self.model is not None:
            alpha_bps, tox_prob = _eval_model(self.model, feat)
        else:
            alpha_bps = float(0.55 * feat[0] + 0.25 * feat[1] + 0.25 * feat[9] + 0.20 * feat[14])
            tox_prob = 0.0

        self.shadow_quotes += 1
        hawkes_imb = float(feat[14])
        toxic_pull = bool(abs(alpha_bps) >= 0.35 or abs(hawkes_imb) >= 0.60)
        if toxic_pull:
            self.toxic_pulls += 1
        return {
            "mid": float(t_mid),
            "spread_bps": float(feat[17]),
            "alpha_bps": float(alpha_bps),
            "toxic_prob": float(tox_prob),
            "hawkes_imb": hawkes_imb,
            "toxic_pull": toxic_pull,
        }


async def run_live_shadow_async(
    target_symbol: str = "solusdc",
    leader_symbol: str = "solusdt",
    duration_sec: int = 30,
    model_path: Path | None = None,
) -> dict[str, Any]:
    import websockets  # type: ignore

    target_symbol = target_symbol.lower()
    leader_symbol = leader_symbol.lower()
    model_bundle = json.loads(model_path.read_text()) if model_path and model_path.exists() else None
    state = LiveShadowState(model_bundle=model_bundle)

    streams = "/".join(
        [
            f"{target_symbol}@bookTicker",
            f"{target_symbol}@aggTrade",
            f"{leader_symbol}@bookTicker",
            f"{leader_symbol}@aggTrade",
        ]
    )
    url = f"wss://fstream.binance.com/stream?streams={streams}"

    feed_delays_ms: list[float] = []
    proc_times_us: list[float] = []
    end_t = time.monotonic() + duration_sec
    events = 0
    last_decision = None

    async with websockets.connect(url, ping_interval=20) as ws:
        while time.monotonic() < end_t:
            raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
            t0 = time.perf_counter_ns()
            rx_ms = int(time.time() * 1000.0)
            msg = json.loads(raw)
            stream = str(msg.get("stream", "")).lower()
            data = msg.get("data", {})
            ev_ms = int(data.get("E", rx_ms))
            feed_delays_ms.append(float(rx_ms - ev_ms))
            is_target = stream.startswith(f"{target_symbol}@")

            if stream.endswith("@bookticker"):
                state.on_book(
                    is_target,
                    float(data["b"]),
                    float(data["B"]),
                    float(data["a"]),
                    float(data["A"]),
                    ev_ms,
                )
            elif stream.endswith("@aggtrade"):
                state.on_trade(
                    is_target,
                    float(data["p"]),
                    float(data["q"]),
                    bool(data["m"]),
                    ev_ms,
                )
            last_decision = state.shadow_decision(ev_ms)
            proc_times_us.append((time.perf_counter_ns() - t0) / 1000.0)
            events += 1

    feed_delays_ms.sort()
    proc_times_us.sort()
    return {
        "target_symbol": target_symbol.upper(),
        "leader_symbol": leader_symbol.upper(),
        "model_loaded": model_bundle is not None,
        "events_processed": events,
        "shadow_quotes_evaluated": state.shadow_quotes,
        "toxic_shield_triggers": state.toxic_pulls,
        "duration_sec": duration_sec,
        "feed_clock_skew_plus_net_p50_ms": feed_delays_ms[len(feed_delays_ms) // 2] if feed_delays_ms else 0.0,
        "proc_p50_us": proc_times_us[len(proc_times_us) // 2] if proc_times_us else 0.0,
        "proc_p99_us": proc_times_us[(len(proc_times_us) * 99) // 100] if proc_times_us else 0.0,
        "last_shadow_decision": last_decision,
    }


def main() -> None:
    import argparse

    p = argparse.ArgumentParser(description="Read-only public WebSocket shadow observer (no orders)")
    p.add_argument("--target", default="solusdc")
    p.add_argument("--leader", default="solusdt")
    p.add_argument("--duration-sec", type=int, default=30)
    p.add_argument("--model-json", type=Path, default=Path(".research-output/models/solusdc/model.json"))
    args = p.parse_args()
    res = asyncio.run(run_live_shadow_async(args.target, args.leader, args.duration_sec, args.model_json))
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
