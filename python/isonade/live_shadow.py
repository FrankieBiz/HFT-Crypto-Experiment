"""Read-only public Binance Futures WebSocket shadow & paper-trading runner (no API keys, no live orders)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import signal
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from .fetch import PAIR_SPECS, PairSpec


def _eval_model_v4(bundle: dict[str, Any], raw_feat: np.ndarray) -> dict[str, float]:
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

    def sigmoid_head(key: str) -> float:
        spec = bundle.get(key)
        if spec is None:
            return 0.0
        logit = max(-20.0, min(20.0, predict_one(spec)))
        return 1.0 / (1.0 + math.exp(-logit))

    fair_1s = predict_one(bundle["fair_model"])
    meso = predict_one(bundle["meso_model"]) if bundle.get("meso_model") is not None else 0.0
    alpha = (0.65 * fair_1s + 0.35 * meso) if bundle.get("meso_model") is not None else fair_1s
    return {
        "fair_1s_bps": fair_1s,
        "fair_meso_bps": meso,
        "alpha_bps": alpha,
        "tox_prob": sigmoid_head("toxic_model"),
        "tox_down_prob": sigmoid_head("toxic_down_model"),
        "tox_up_prob": sigmoid_head("toxic_up_model"),
    }


def _eval_model(bundle: dict[str, Any], raw_feat: np.ndarray) -> tuple[float, float]:
    out = _eval_model_v4(bundle, raw_feat)
    return out["alpha_bps"], max(out["tox_prob"], out["tox_down_prob"], out["tox_up_prob"])


class LiveShadowState:
    """Pure in-memory 28-feature Hawkes + cross-asset shadow quote tracker."""

    def __init__(self, model_bundle: dict[str, Any] | None = None) -> None:
        self.model = model_bundle
        self.t_bid = self.t_ask = self.t_bq = self.t_aq = 0.0
        self.l_bid = self.l_ask = self.l_bq = self.l_aq = 0.0
        self.t_prev = None
        self.l_prev = None
        self.t_ofi_f = self.t_ofi_s = self.t_ofi_10s = 0.0
        self.l_ofi_f = self.l_ofi_s = self.l_ofi_10s = 0.0
        self.t_depth = self.l_depth = 1.0
        self.t_ema_100 = self.t_ema_500 = self.t_ema_5s = 0.0
        self.l_ema_100 = self.l_ema_500 = self.l_ema_2s = self.l_ema_10s = 0.0
        self.t_last_ms = self.l_last_ms = 0
        self.basis_slow = self.basis_fast = 0.0
        self.has_basis = False
        self.last_basis_ms = 0
        self.spot_price = 0.0
        self.spot_ts_ms = 0
        self.spot_basis_slow = 0.0
        self.has_spot_basis = False
        self.last_spot_basis_ms = 0
        self.hb_f = self.hs_f = self.hb_s = self.hs_s = self.hb_10s = self.hs_10s = 0.0
        self.last_hawkes_ms = 0
        self.t_signed_vol_5s = 0.0
        self.last_tvol_ms = 0
        self.ewma_var = 0.25
        self.ewma_var_slow = 0.25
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
                self.t_ema_100 = self.t_ema_500 = self.t_ema_5s = mid
                self.t_last_ms = ts_ms
            else:
                pb, pbq, pa, paq = self.t_prev
                e = (bq if bid >= pb else 0.0) - (pbq if bid <= pb else 0.0) - (aq if ask <= pa else 0.0) + (paq if ask >= pa else 0.0)
                dt = max(0, ts_ms - self.t_last_ms)
                self.t_ofi_f = self._decay(self.t_ofi_f, dt, 100.0) + e
                self.t_ofi_s = self._decay(self.t_ofi_s, dt, 1000.0) + e
                self.t_ofi_10s = self._decay(self.t_ofi_10s, dt, 10000.0) + e
                ad = 1.0 - min(0.99, math.exp(-dt / 2000.0))
                self.t_depth = (1.0 - ad) * self.t_depth + ad * avg_d
                if dt > 0:
                    self.t_ema_100 += (1.0 - math.exp(-dt / 100.0)) * (mid - self.t_ema_100)
                    self.t_ema_500 += (1.0 - math.exp(-dt / 500.0)) * (mid - self.t_ema_500)
                    self.t_ema_5s += (1.0 - math.exp(-dt / 5000.0)) * (mid - self.t_ema_5s)
                self.t_prev = (bid, bq, ask, aq)
                self.t_last_ms = ts_ms
        else:
            self.l_bid, self.l_bq, self.l_ask, self.l_aq = bid, bq, ask, aq
            if self.l_prev is None:
                self.l_prev = (bid, bq, ask, aq)
                self.l_depth = avg_d
                self.l_ema_100 = self.l_ema_500 = self.l_ema_2s = self.l_ema_10s = mid
                self.l_last_ms = ts_ms
                self.prev_l_mid = mid
                self.last_vol_ms = ts_ms
            else:
                pb, pbq, pa, paq = self.l_prev
                e = (bq if bid >= pb else 0.0) - (pbq if bid <= pb else 0.0) - (aq if ask <= pa else 0.0) + (paq if ask >= pa else 0.0)
                dt = max(0, ts_ms - self.l_last_ms)
                self.l_ofi_f = self._decay(self.l_ofi_f, dt, 100.0) + e
                self.l_ofi_s = self._decay(self.l_ofi_s, dt, 1000.0) + e
                self.l_ofi_10s = self._decay(self.l_ofi_10s, dt, 10000.0) + e
                ad = 1.0 - min(0.99, math.exp(-dt / 2000.0))
                self.l_depth = (1.0 - ad) * self.l_depth + ad * avg_d
                if dt > 0:
                    self.l_ema_100 += (1.0 - math.exp(-dt / 100.0)) * (mid - self.l_ema_100)
                    self.l_ema_500 += (1.0 - math.exp(-dt / 500.0)) * (mid - self.l_ema_500)
                    self.l_ema_2s += (1.0 - math.exp(-dt / 2000.0)) * (mid - self.l_ema_2s)
                    self.l_ema_10s += (1.0 - math.exp(-dt / 10000.0)) * (mid - self.l_ema_10s)
                    ret_bps = ((mid - self.prev_l_mid) / self.prev_l_mid) * 1e4
                    av = 1.0 - math.exp(-dt / 5000.0)
                    avs = 1.0 - math.exp(-dt / 60000.0)
                    inst_v = min(400.0, ret_bps * ret_bps)
                    self.ewma_var = (1.0 - av) * self.ewma_var + av * inst_v
                    self.ewma_var_slow = (1.0 - avs) * self.ewma_var_slow + avs * inst_v
                    self.prev_l_mid = mid
                    self.last_vol_ms = ts_ms
                self.l_prev = (bid, bq, ask, aq)
                self.l_last_ms = ts_ms

        if self.t_bid > 0 and self.l_bid > 0:
            t_mid = 0.5 * (self.t_bid + self.t_ask)
            l_mid = 0.5 * (self.l_bid + self.l_ask)
            log_b = math.log(t_mid / l_mid)
            if not self.has_basis:
                self.basis_slow = self.basis_fast = log_b
                self.has_basis = True
                self.last_basis_ms = ts_ms
            else:
                dt = max(0, ts_ms - self.last_basis_ms)
                if dt > 0:
                    a = 1.0 - math.exp(-dt / 30000.0)
                    af = 1.0 - math.exp(-dt / 1000.0)
                    self.basis_slow += a * (log_b - self.basis_slow)
                    self.basis_fast += af * (log_b - self.basis_fast)
                    self.last_basis_ms = ts_ms

    def _update_spot_basis(self, ts_ms: int) -> None:
        if self.t_bid <= 0 or self.spot_price <= 0.0:
            return
        t_mid = 0.5 * (self.t_bid + self.t_ask)
        log_b = math.log(t_mid / self.spot_price)
        if not self.has_spot_basis:
            self.spot_basis_slow = log_b
            self.has_spot_basis = True
            self.last_spot_basis_ms = ts_ms
        else:
            dt = max(0, ts_ms - self.last_spot_basis_ms)
            if dt > 0:
                a = 1.0 - math.exp(-dt / 30000.0)
                self.spot_basis_slow += a * (log_b - self.spot_basis_slow)
                self.last_spot_basis_ms = ts_ms

    def on_trade(
        self,
        is_target: bool,
        price: float,
        qty: float,
        is_buyer_maker: bool,
        ts_ms: int,
        is_spot: bool = False,
    ) -> None:
        if self.last_hawkes_ms > 0 and ts_ms >= self.last_hawkes_ms:
            dt = ts_ms - self.last_hawkes_ms
            self.hb_f = self._decay(self.hb_f, dt, 100.0)
            self.hs_f = self._decay(self.hs_f, dt, 100.0)
            self.hb_s = self._decay(self.hb_s, dt, 1000.0)
            self.hs_s = self._decay(self.hs_s, dt, 1000.0)
            self.hb_10s = self._decay(self.hb_10s, dt, 10000.0)
            self.hs_10s = self._decay(self.hs_10s, dt, 10000.0)
        self.last_hawkes_ms = max(self.last_hawkes_ms, ts_ms)
        usd = max(1.0, price * qty)
        role_w = 1.1 if is_target else (0.9 if is_spot else 1.0)
        w = max(0.15, min(4.0, math.log(1.0 + usd / 500.0))) * role_w
        if is_buyer_maker:
            self.hs_f += w
            self.hs_s += w
            self.hs_10s += w
        else:
            self.hb_f += w
            self.hb_s += w
            self.hb_10s += w
        if is_target:
            dt_tv = max(0, ts_ms - self.last_tvol_ms)
            if self.last_tvol_ms > 0:
                self.t_signed_vol_5s = self._decay(self.t_signed_vol_5s, dt_tv, 5000.0)
            self.last_tvol_ms = ts_ms
            self.t_signed_vol_5s += -qty if is_buyer_maker else qty
        if is_spot and price > 0.0:
            self.spot_price = price
            self.spot_ts_ms = ts_ms
            self._update_spot_basis(ts_ms)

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
        hb_10s = self._decay(self.hb_10s, dt_h, 10000.0)
        hs_10s = self._decay(self.hs_10s, dt_h, 10000.0)

        spot_disloc_bps = 0.0
        if self.has_spot_basis and (now_ms - self.spot_ts_ms) <= 2000 and self.spot_price > 0.0:
            spot_fair = self.spot_price * math.exp(self.spot_basis_slow)
            spot_disloc_bps = ((spot_fair - t_mid) / t_mid) * 1e4

        dt_l = max(0, now_ms - self.l_last_ms)
        dt_t = max(0, now_ms - self.t_last_ms)
        dt_tv = max(0, now_ms - self.last_tvol_ms)
        t_flow_5s = self._decay(self.t_signed_vol_5s, dt_tv, 5000.0) / max(1e-6, self.t_depth)
        vol_burst = max(0.1, min(10.0, math.sqrt(max(1e-6, self.ewma_var) / max(1e-6, self.ewma_var_slow))))

        feat = np.array(
            [
                ((l_mid * math.exp(self.basis_slow) - t_mid) / t_mid) * 1e4,
                ((l_micro - l_mid) / l_mid) * 1e4,
                ((t_micro - t_mid) / t_mid) * 1e4,
                (self.l_bq - self.l_aq) / (self.l_bq + self.l_aq),
                (self.t_bq - self.t_aq) / (self.t_bq + self.t_aq),
                self._decay(self.l_ofi_f, dt_l, 100.0) / self.l_depth,
                self._decay(self.l_ofi_s, dt_l, 1000.0) / self.l_depth,
                self._decay(self.t_ofi_f, dt_t, 100.0) / self.t_depth,
                self._decay(self.t_ofi_s, dt_t, 1000.0) / self.t_depth,
                ((l_mid - self.l_ema_100) / l_mid) * 1e4,
                ((l_mid - self.l_ema_500) / l_mid) * 1e4,
                ((l_mid - self.l_ema_2s) / l_mid) * 1e4,
                ((t_mid - self.t_ema_100) / t_mid) * 1e4,
                ((t_mid - self.t_ema_500) / t_mid) * 1e4,
                (hb_f - hs_f) / (hb_f + hs_f + 1e-6),
                (hb_s - hs_s) / (hb_s + hs_s + 1e-6),
                math.log(1.0 + hb_f + hs_f),
                ((self.t_ask - self.t_bid) / t_mid) * 1e4,
                spot_disloc_bps,
                math.sqrt(max(1e-6, self.ewma_var)),
                self._decay(self.l_ofi_10s, dt_l, 10000.0) / self.l_depth,
                self._decay(self.t_ofi_10s, dt_t, 10000.0) / self.t_depth,
                ((l_mid - self.l_ema_10s) / l_mid) * 1e4,
                ((t_mid - self.t_ema_5s) / t_mid) * 1e4,
                (hb_10s - hs_10s) / (hb_10s + hs_10s + 1e-6),
                (self.basis_fast - self.basis_slow) * 1e4,
                t_flow_5s,
                vol_burst,
            ],
            dtype=float,
        )
        if self.model is not None:
            pred = _eval_model_v4(self.model, feat)
            alpha_bps = pred["alpha_bps"]
            tox_prob = max(pred["tox_prob"], pred["tox_down_prob"], pred["tox_up_prob"])
            tox_down_prob = pred["tox_down_prob"]
            tox_up_prob = pred["tox_up_prob"]
        else:
            alpha_bps = float(0.55 * feat[0] + 0.25 * feat[1] + 0.25 * feat[9] + 0.20 * feat[14])
            tox_prob = 0.0
            tox_down_prob = 0.0
            tox_up_prob = 0.0

        self.shadow_quotes += 1
        hawkes_imb = float(feat[14])
        toxic_pull = bool(abs(alpha_bps) >= 0.35 or abs(hawkes_imb) >= 0.60 or tox_prob >= 0.65)
        if toxic_pull:
            self.toxic_pulls += 1
        return {
            "mid": float(t_mid),
            "spread_bps": float(feat[17]),
            "alpha_bps": float(alpha_bps),
            "toxic_prob": float(tox_prob),
            "tox_down_prob": float(tox_down_prob),
            "tox_up_prob": float(tox_up_prob),
            "hawkes_imb": hawkes_imb,
            "toxic_pull": toxic_pull,
        }


def resolve_pair_spec(target_symbol: str) -> PairSpec:
    key = target_symbol.lower()
    if key in PAIR_SPECS:
        return PAIR_SPECS[key]
    return PairSpec(
        name=key,
        target_symbol=target_symbol.upper(),
        leader_symbol=target_symbol.upper(),
        spot_symbol=target_symbol.upper(),
        tick_size="0.001",
        lot_size="0.01",
        order_notional_usd=1000.0,
        max_pos_notional_usd=4000.0,
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(path)


class RustLivePaperBridge:
    """Async bridge driving compiled Rust `hft_cli live-paper` for fill/P&L simulation."""

    def __init__(
        self,
        hft_cli_bin: Path,
        spec: PairSpec,
        strategy_path: Path | None,
        model_path: Path | None,
        feed_latency_ms: int = 5,
        order_latency_ms: int = 5,
        cancel_latency_ms: int = 5,
        capital_usd: float = 25_000.0,
        max_daily_loss_usd: float = 500.0,
        snapshot_interval_ms: int = 1_000,
        fills_log_path: Path | None = None,
        status_path: Path | None = None,
        log_events: bool = False,
        telemetry_fn: Any = None,
    ) -> None:
        self.hft_cli_bin = hft_cli_bin
        self.spec = spec
        self.strategy_path = strategy_path
        self.model_path = model_path
        self.feed_latency_ms = feed_latency_ms
        self.order_latency_ms = order_latency_ms
        self.cancel_latency_ms = cancel_latency_ms
        self.capital_usd = capital_usd
        self.max_daily_loss_usd = max_daily_loss_usd
        self.snapshot_interval_ms = snapshot_interval_ms
        self.fills_log_path = fills_log_path
        self.status_path = status_path
        self.log_events = log_events
        self.telemetry_fn = telemetry_fn
        self.proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self.latest_snapshot: dict[str, Any] | None = None
        self.recent_fills: deque[dict[str, Any]] = deque(maxlen=50)
        self._pending_writes = 0

    async def start(self) -> None:
        cmd = [
            str(self.hft_cli_bin),
            "live-paper",
            "--tick-size",
            self.spec.tick_size,
            "--lot-size",
            self.spec.lot_size,
            "--feed-latency-ms",
            str(self.feed_latency_ms),
            "--order-latency-ms",
            str(self.order_latency_ms),
            "--cancel-latency-ms",
            str(self.cancel_latency_ms),
            "--maker-bps",
            str(self.spec.default_maker_bps),
            "--taker-bps",
            str(self.spec.default_taker_bps),
            "--capital-usd",
            str(self.capital_usd),
            "--max-pos-usd",
            str(self.spec.max_pos_notional_usd),
            "--max-order-usd",
            str(self.spec.order_notional_usd),
            "--max-daily-loss-usd",
            str(self.max_daily_loss_usd),
            "--snapshot-interval-ms",
            str(self.snapshot_interval_ms),
        ]
        if self.strategy_path and self.strategy_path.exists():
            cmd.extend(["--strategy-json", str(self.strategy_path)])
        if self.model_path and self.model_path.exists():
            cmd.extend(["--model-json", str(self.model_path)])

        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=1024 * 1024,
        )
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        fills_fh = None
        if self.fills_log_path is not None:
            self.fills_log_path.parent.mkdir(parents=True, exist_ok=True)
            fills_fh = self.fills_log_path.open("a", encoding="utf-8")
        try:
            while True:
                raw = await self.proc.stdout.readline()
                if not raw:
                    break
                msg = json.loads(raw.decode("utf-8"))
                mtype = msg.get("type")
                data = msg.get("data")
                if mtype == "fill" and isinstance(data, dict):
                    self.recent_fills.append(data)
                    if fills_fh is not None:
                        fills_fh.write(json.dumps(data) + "\n")
                        fills_fh.flush()
                    if self.log_events:
                        print(
                            f"[FILL] {data['side']} {data['qty']:.4f} @ {data['price_usd']:.4f} "
                            f"fee=${data['fee_usd']:.4f} pos={data['position_after']:.4f} "
                            f"net_pnl=${data['net_pnl_usd']:+.4f}",
                            file=sys.stderr,
                            flush=True,
                        )
                elif mtype == "snapshot" and isinstance(data, dict):
                    self.latest_snapshot = data
                    if self.status_path is not None:
                        extra = self.telemetry_fn() if self.telemetry_fn else {}
                        payload = {
                            **extra,
                            "updated_utc": datetime.now(timezone.utc).isoformat(),
                            "paper": data,
                            "recent_fills": list(self.recent_fills),
                        }
                        _atomic_write_json(self.status_path, payload)
                    if self.log_events:
                        print(
                            f"[PAPER] mid={data['target_mid']:.4f} pos={data['position_qty']:.4f} "
                            f"fills={data['fills_total']} open={data['open_orders']} "
                            f"eq=${data['equity_usd']:.2f} pnl=${data['net_pnl_usd']:+.4f}",
                            file=sys.stderr,
                            flush=True,
                        )
        finally:
            if fills_fh is not None:
                fills_fh.close()

    async def send(self, event: dict[str, Any], flush: bool = False) -> None:
        if self.proc is None or self.proc.stdin is None or self.proc.returncode is not None:
            return
        line = (json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8")
        self.proc.stdin.write(line)
        self._pending_writes += 1
        if flush or self._pending_writes >= 32:
            await self.proc.stdin.drain()
            self._pending_writes = 0

    async def close(self) -> dict[str, Any] | None:
        if self.proc is None:
            return self.latest_snapshot
        if self.proc.stdin is not None and not self.proc.stdin.is_closing():
            with contextlib.suppress(Exception):
                await self.proc.stdin.drain()
                self.proc.stdin.write_eof()
                self.proc.stdin.close()
        if self._reader_task is not None:
            await self._reader_task
        rc = await self.proc.wait()
        if rc != 0:
            err_txt = ""
            if self.proc.stderr is not None:
                err_txt = (await self.proc.stderr.read()).decode("utf-8", errors="replace")
            raise RuntimeError(f"hft_cli live-paper exited with code {rc}: {err_txt}")
        return self.latest_snapshot


def _build_paper_event(stream_name: str, role: str, data: dict[str, Any], ev_ms: int) -> dict[str, Any] | None:
    if stream_name.endswith("@bookticker"):
        return {
            "type": "book",
            "stream": role,
            "ts_engine_ms": ev_ms,
            "ts_feed_ms": ev_ms,
            "bid": str(data["b"]),
            "bid_qty": str(data["B"]),
            "ask": str(data["a"]),
            "ask_qty": str(data["A"]),
        }
    if stream_name.endswith("@aggtrade"):
        return {
            "type": "trade",
            "stream": role,
            "ts_engine_ms": ev_ms,
            "ts_feed_ms": ev_ms,
            "price": str(data["p"]),
            "qty": str(data["q"]),
            "is_buyer_maker": bool(data["m"]),
        }
    return None


async def run_live_shadow_async(
    target_symbol: str = "btcusdc",
    leader_symbol: str | None = None,
    spot_symbol: str | None = None,
    include_spot: bool = True,
    duration_sec: int = 30,
    model_path: Path | None = None,
    strategy_path: Path | None = None,
    hft_cli_bin: Path | None = Path("target/release/hft_cli"),
    out_dir: Path = Path(".research-output/live"),
    feed_latency_ms: int = 5,
    order_latency_ms: int = 5,
    cancel_latency_ms: int = 5,
    capital_usd: float = 25_000.0,
    max_daily_loss_usd: float = 500.0,
    snapshot_interval_ms: int = 1_000,
    enable_rust_paper: bool = True,
    log_events: bool = False,
) -> dict[str, Any]:
    import websockets  # type: ignore

    target_symbol = target_symbol.lower()
    spec = resolve_pair_spec(target_symbol)
    leader_symbol = (leader_symbol or spec.leader_symbol).lower()
    resolved_spot = (spot_symbol or spec.spot_symbol).lower() if include_spot else ""

    if strategy_path is None:
        default_strat = Path("configs") / f"{target_symbol}_hawkes_ml.strategy.json"
        if default_strat.exists():
            strategy_path = default_strat
    if model_path is None:
        for base in (Path(".research-output/models"), Path("models")):
            cand = base / target_symbol / "model.json"
            if cand.exists():
                model_path = cand
                break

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
    fut_url = f"wss://fstream.binance.com/stream?streams={streams}"
    spot_url = f"wss://data-stream.binance.vision/ws/{resolved_spot}@aggTrade" if resolved_spot else ""

    feed_delays_ms: deque[float] = deque(maxlen=10_000)
    proc_times_us: deque[float] = deque(maxlen=10_000)
    start_mono = time.monotonic()
    end_t = float("inf") if duration_sec <= 0 else start_mono + duration_sec
    events = 0
    spot_events = 0
    reconnects = 0
    last_decision: dict[str, Any] | None = None
    stop_event = asyncio.Event()
    proc_lock = asyncio.Lock()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop_event.set)

    use_rust = bool(enable_rust_paper and hft_cli_bin is not None and hft_cli_bin.exists())
    status_path = out_dir / f"{target_symbol}_status.json"
    fills_path = out_dir / f"{target_symbol}_fills.jsonl"

    def telemetry_snapshot() -> dict[str, Any]:
        fd = sorted(feed_delays_ms)
        pt = sorted(proc_times_us)
        return {
            "target_symbol": target_symbol.upper(),
            "leader_symbol": leader_symbol.upper(),
            "spot_symbol": resolved_spot.upper() if resolved_spot else None,
            "paper_engine": "rust_hft_cli" if use_rust else "python_signal_only",
            "model_loaded": model_bundle is not None,
            "strategy_loaded": bool(strategy_path and strategy_path.exists()),
            "simulated_rtt_ms": int(feed_latency_ms + order_latency_ms),
            "events_processed": events,
            "spot_events_processed": spot_events,
            "reconnects": reconnects,
            "shadow_quotes_evaluated": state.shadow_quotes,
            "toxic_shield_triggers": state.toxic_pulls,
            "uptime_sec": round(time.monotonic() - start_mono, 2),
            "feed_clock_skew_plus_net_p50_ms": fd[len(fd) // 2] if fd else 0.0,
            "proc_p50_us": pt[len(pt) // 2] if pt else 0.0,
            "proc_p99_us": pt[(len(pt) * 99) // 100] if pt else 0.0,
            "last_shadow_decision": last_decision,
        }

    bridge: RustLivePaperBridge | None = None
    if use_rust:
        assert hft_cli_bin is not None
        bridge = RustLivePaperBridge(
            hft_cli_bin=hft_cli_bin,
            spec=spec,
            strategy_path=strategy_path,
            model_path=model_path,
            feed_latency_ms=feed_latency_ms,
            order_latency_ms=order_latency_ms,
            cancel_latency_ms=cancel_latency_ms,
            capital_usd=capital_usd,
            max_daily_loss_usd=max_daily_loss_usd,
            snapshot_interval_ms=snapshot_interval_ms,
            fills_log_path=fills_path,
            status_path=status_path,
            log_events=log_events,
            telemetry_fn=telemetry_snapshot,
        )
        await bridge.start()

    async def process_msg(raw: str, is_spot_stream: bool) -> None:
        nonlocal events, spot_events, last_decision
        t0 = time.perf_counter_ns()
        rx_ms = int(time.time() * 1000.0)
        msg = json.loads(raw)
        if is_spot_stream:
            stream = f"{resolved_spot}@aggtrade"
            data = msg
            role = "spot"
            is_target = False
        else:
            stream = str(msg.get("stream", "")).lower()
            data = msg.get("data", {})
            is_target = stream.startswith(f"{target_symbol}@")
            role = "target" if is_target else "leader"

        ev_ms = int(data.get("E", rx_ms))
        if not is_spot_stream:
            feed_delays_ms.append(float(rx_ms - ev_ms))

        async with proc_lock:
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
                    is_spot=is_spot_stream,
                )

            last_decision = state.shadow_decision(ev_ms)
            if bridge is not None:
                ev = _build_paper_event(stream, role, data, ev_ms)
                if ev is not None:
                    await bridge.send(ev)

            proc_times_us.append((time.perf_counter_ns() - t0) / 1000.0)
            events += 1
            if is_spot_stream:
                spot_events += 1

    async def ws_worker(ws_url: str, is_spot_stream: bool) -> None:
        nonlocal reconnects
        backoff = 1.0
        while not stop_event.is_set() and time.monotonic() < end_t:
            try:
                async with websockets.connect(ws_url, ping_interval=20, open_timeout=15) as ws:
                    backoff = 1.0
                    while not stop_event.is_set() and time.monotonic() < end_t:
                        wait_s = min(0.5, max(0.05, end_t - time.monotonic())) if math.isfinite(end_t) else 0.5
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=wait_s)
                        except asyncio.TimeoutError:
                            if not is_spot_stream and bridge is not None:
                                async with proc_lock:
                                    await bridge.send({"type": "clock", "ts_ms": int(time.time() * 1000.0)}, flush=True)
                            continue
                        await process_msg(raw, is_spot_stream)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if stop_event.is_set() or time.monotonic() >= end_t:
                    break
                reconnects += 1
                if log_events:
                    tag = "SPOT" if is_spot_stream else "FUT"
                    print(f"[{tag} WS RECONNECT #{reconnects}] {exc}", file=sys.stderr, flush=True)
                await asyncio.sleep(min(backoff, max(0.1, end_t - time.monotonic())) if math.isfinite(end_t) else backoff)
                backoff = min(15.0, backoff * 2.0)

    workers = [asyncio.create_task(ws_worker(fut_url, False))]
    if spot_url:
        workers.append(asyncio.create_task(ws_worker(spot_url, True)))

    try:
        await asyncio.gather(*workers)
    finally:
        for w in workers:
            if not w.done():
                w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)
        paper_snap = await bridge.close() if bridge is not None else None

    result = telemetry_snapshot()
    result["duration_sec"] = duration_sec
    if paper_snap is not None:
        result["paper"] = paper_snap
        result["recent_fills"] = list(bridge.recent_fills) if bridge is not None else []
        result["status_file"] = str(status_path)
        result["fills_file"] = str(fills_path)
    else:
        _atomic_write_json(status_path, {**result, "updated_utc": datetime.now(timezone.utc).isoformat()})
        result["status_file"] = str(status_path)
    return result


def main() -> None:
    import argparse

    p = argparse.ArgumentParser(description="Read-only public WebSocket shadow & paper-trading engine (no live orders)")
    p.add_argument("--target", default="btcusdc")
    p.add_argument("--leader", default=None)
    p.add_argument("--spot", default=None)
    p.add_argument("--no-spot", action="store_true")
    p.add_argument("--duration-sec", type=int, default=30, help="Run duration in seconds (<= 0 runs continuously 24/7)")
    p.add_argument("--model-json", type=Path, default=None)
    p.add_argument("--strategy-json", type=Path, default=None)
    p.add_argument("--hft-cli", type=Path, default=Path("target/release/hft_cli"))
    p.add_argument("--out-dir", type=Path, default=Path(".research-output/live"))
    p.add_argument("--feed-latency-ms", type=int, default=5)
    p.add_argument("--order-latency-ms", type=int, default=5)
    p.add_argument("--cancel-latency-ms", type=int, default=5)
    p.add_argument("--capital-usd", type=float, default=25_000.0)
    p.add_argument("--max-daily-loss-usd", type=float, default=500.0)
    p.add_argument("--snapshot-interval-ms", type=int, default=1_000)
    p.add_argument("--no-rust", action="store_true")
    p.add_argument("--log-events", action="store_true")
    args = p.parse_args()

    try:
        res = asyncio.run(
            run_live_shadow_async(
                target_symbol=args.target,
                leader_symbol=args.leader,
                spot_symbol=args.spot,
                include_spot=not args.no_spot,
                duration_sec=args.duration_sec,
                model_path=args.model_json,
                strategy_path=args.strategy_json,
                hft_cli_bin=args.hft_cli,
                out_dir=args.out_dir,
                feed_latency_ms=args.feed_latency_ms,
                order_latency_ms=args.order_latency_ms,
                cancel_latency_ms=args.cancel_latency_ms,
                capital_usd=args.capital_usd,
                max_daily_loss_usd=args.max_daily_loss_usd,
                snapshot_interval_ms=args.snapshot_interval_ms,
                enable_rust_paper=not args.no_rust,
                log_events=args.log_events,
            )
        )
    except KeyboardInterrupt:
        return
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
