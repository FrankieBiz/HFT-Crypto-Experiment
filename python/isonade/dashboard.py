"""Lightweight read-only local HTTP dashboard for Isonade live paper trading."""

from __future__ import annotations

import argparse
import json
import signal
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _read_jsonl_safe(path: Path, max_lines: int = 20_000) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: deque[dict[str, Any]] = deque(maxlen=max_lines)
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    rows.append(item)
    except OSError:
        return []
    return list(rows)


def _stitch_fill_sessions(fills: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, float]:
    """Attach continuous cumulative P&L across restarts when order IDs reset."""
    if not fills:
        return [], 0, 0.0

    stitched: list[dict[str, Any]] = []
    session_idx = 0
    prior_offset = 0.0
    prev_oid: int | None = None
    prev_net = 0.0

    for item in fills:
        oid = int(item.get("client_order_id", 0))
        net = float(item.get("net_pnl_usd", 0.0))
        if prev_oid is not None and oid <= prev_oid:
            prior_offset += prev_net
            session_idx += 1
        cum_pnl = prior_offset + net
        row = {
            "ts_ms": int(item.get("ts_ms", 0)),
            "session": session_idx + 1,
            "client_order_id": oid,
            "side": str(item.get("side", "")),
            "price_usd": float(item.get("price_usd", 0.0)),
            "qty": float(item.get("qty", 0.0)),
            "notional_usd": float(item.get("notional_usd", 0.0)),
            "fee_usd": float(item.get("fee_usd", 0.0)),
            "is_maker": bool(item.get("is_maker", True)),
            "during_cancel_race": bool(item.get("during_cancel_race", False)),
            "position_after": float(item.get("position_after", 0.0)),
            "equity_usd": float(item.get("equity_usd", 25_000.0)),
            "session_pnl_usd": net,
            "cumulative_pnl_usd": cum_pnl,
        }
        stitched.append(row)
        prev_oid = oid
        prev_net = net

    return stitched, session_idx + 1, prior_offset


def _parse_iso_age_sec(updated_utc: str | None, now_sec: float) -> float | None:
    if not updated_utc:
        return None
    try:
        dt = datetime.fromisoformat(updated_utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, now_sec - dt.timestamp())
    except ValueError:
        return None


class TelemetrySampler:
    """Polls live status JSON periodically and persists a compact time-series ring."""

    def __init__(
        self,
        status_path: Path,
        history_path: Path,
        poll_sec: float = 2.0,
        max_points: int = 14_400,
    ) -> None:
        self.status_path = status_path
        self.history_path = history_path
        self.poll_sec = poll_sec
        self.max_points = max_points
        self._lock = threading.Lock()
        self._points: deque[dict[str, Any]] = deque(maxlen=max_points)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_sig: tuple[str, int, int] | None = None
        self._load_existing()

    def _load_existing(self) -> None:
        existing = _read_jsonl_safe(self.history_path, max_lines=self.max_points)
        with self._lock:
            for pt in existing:
                self._points.append(pt)
            if existing:
                last = existing[-1]
                self._last_sig = (
                    str(last.get("updated_utc", "")),
                    int(last.get("events_processed", 0)),
                    int(last.get("fills_total", 0)),
                )

    def sample_once(self) -> dict[str, Any] | None:
        status = _read_json_safe(self.status_path)
        if not status:
            return None
        paper = status.get("paper") or {}
        dec = status.get("last_shadow_decision") or {}
        updated_utc = str(status.get("updated_utc") or "")
        events_processed = int(status.get("events_processed", 0))
        fills_total = int(paper.get("fills_total", 0))
        sig = (updated_utc, events_processed, fills_total)

        target_mid = float(paper.get("target_mid") or dec.get("mid") or 0.0)
        if target_mid <= 0.0:
            return None

        with self._lock:
            if sig == self._last_sig:
                return None
            prev = self._points[-1] if self._points else None
            wall_ms = int(time.time() * 1000.0)
            ev_rate = 0.0
            if prev is not None:
                dt_s = max(0.5, (wall_ms - int(prev.get("wall_ms", wall_ms))) / 1000.0)
                d_ev = events_processed - int(prev.get("events_processed", events_processed))
                if d_ev >= 0:
                    ev_rate = round(d_ev / dt_s, 1)

            pt = {
                "wall_ms": wall_ms,
                "updated_utc": updated_utc,
                "events_processed": events_processed,
                "events_per_sec": ev_rate,
                "target_mid": target_mid,
                "leader_mid": float(paper.get("leader_mid") or 0.0),
                "spread_bps": float(paper.get("spread_bps") or dec.get("spread_bps") or 0.0),
                "net_pnl_usd": float(paper.get("net_pnl_usd") or 0.0),
                "position_qty": float(paper.get("position_qty") or 0.0),
                "fills_total": fills_total,
                "alpha_bps": float(dec.get("alpha_bps") or 0.0),
                "hawkes_imb": float(dec.get("hawkes_imb") or 0.0),
                "tox_down_prob": float(dec.get("tox_down_prob") or dec.get("toxic_prob") or 0.0),
                "tox_up_prob": float(dec.get("tox_up_prob") or dec.get("toxic_prob") or 0.0),
                "toxic_pull": bool(dec.get("toxic_pull", False)),
            }
            self._points.append(pt)
            self._last_sig = sig

        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with self.history_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(pt, separators=(",", ":")) + "\n")
        except OSError:
            pass
        return pt

    def get_points(self, max_out: int = 1_200) -> list[dict[str, Any]]:
        with self._lock:
            pts = list(self._points)
        if len(pts) <= max_out:
            return pts
        step = max(1, len(pts) // max_out)
        sampled = pts[::step]
        if sampled[-1] is not pts[-1]:
            sampled.append(pts[-1])
        return sampled

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self.sample_once()

        def _loop() -> None:
            while not self._stop.wait(self.poll_sec):
                self.sample_once()

        self._thread = threading.Thread(target=_loop, name="telemetry-sampler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def build_dashboard_payload(
    target_symbol: str,
    live_dir: Path,
    proofs_dir: Path = Path("proofs"),
    sampler: TelemetrySampler | None = None,
    now_sec: float | None = None,
) -> dict[str, Any]:
    """Assemble live telemetry, stitched multi-session fills, and OOS baseline for UI."""
    key = target_symbol.lower()
    now_s = time.time() if now_sec is None else now_sec
    status_path = live_dir / f"{key}_status.json"
    pre_restart_path = live_dir / f"{key}_status_session1_pre_restart.json"
    fills_path = live_dir / f"{key}_fills.jsonl"
    oos_path = proofs_dir / "results" / f"{key}_results.json"

    status = _read_json_safe(status_path) or {}
    pre_status = _read_json_safe(pre_restart_path)
    raw_fills = _read_jsonl_safe(fills_path)
    stitched_fills, session_count, prior_offset = _stitch_fill_sessions(raw_fills)

    paper = status.get("paper") or {}
    dec = status.get("last_shadow_decision") or {}
    updated_utc = status.get("updated_utc")
    age_sec = _parse_iso_age_sec(str(updated_utc) if updated_utc else None, now_s)
    if not status:
        health = "offline"
    elif age_sec is not None and age_sec <= 10.0:
        health = "live"
    elif age_sec is not None and age_sec <= 60.0:
        health = "lagging"
    else:
        health = "stale"

    session_net = float(paper.get("net_pnl_usd", 0.0))
    total_fills_live = int(paper.get("fills_total", 0))
    # If the current session has not yet filled, still credit closed pre-restart session offset.
    if stitched_fills:
        last_fill = stitched_fills[-1]
        if total_fills_live > 0:
            cumulative_pnl = prior_offset + session_net
        else:
            cumulative_pnl = float(last_fill["cumulative_pnl_usd"]) + session_net
    elif pre_status:
        cumulative_pnl = float((pre_status.get("paper") or {}).get("net_pnl_usd", 0.0)) + session_net
    else:
        cumulative_pnl = session_net

    total_notional_all = sum(f["notional_usd"] for f in stitched_fills)
    maker_all = sum(1 for f in stitched_fills if f["is_maker"])
    race_all = sum(1 for f in stitched_fills if f["during_cancel_race"])

    oos_summary: dict[str, Any] | None = None
    oos_data = _read_json_safe(oos_path)
    if oos_data:
        ml_oos = (oos_data.get("oos_ablation") or {}).get("hawkes_hybrid_ml")
        vip0 = next(
            (
                row
                for row in (oos_data.get("oos_fee_queue_stress") or [])
                if row.get("fee_regime") == "vip0_2bp" and row.get("queue_regime") == "pessimistic_q0"
            ),
            None,
        )
        if ml_oos:
            oos_summary = {
                "net_pnl_usd": float(ml_oos.get("net_pnl_usd", 0.0)),
                "sharpe_ann_1min": float(ml_oos.get("sharpe_ann_1min", 0.0)),
                "max_drawdown_usd": float(ml_oos.get("max_drawdown_usd", 0.0)),
                "fills_total": int(ml_oos.get("fills_total", 0)),
                "mean_net_markout_2s_bps": float(ml_oos.get("mean_net_markout_2s_bps", 0.0)),
                "vip0_net_pnl_usd": float(vip0["net_pnl_usd"]) if vip0 else None,
                "vip0_sharpe": float(vip0["sharpe_ann_1min"]) if vip0 else None,
            }

    telemetry = sampler.get_points() if sampler is not None else []
    recent_fills = list(reversed(stitched_fills[-80:]))

    return {
        "server_utc": datetime.fromtimestamp(now_s, tz=timezone.utc).isoformat(),
        "target_symbol": str(status.get("target_symbol") or key.upper()),
        "leader_symbol": str(status.get("leader_symbol") or "ETHUSDT"),
        "spot_symbol": status.get("spot_symbol"),
        "health": health,
        "status_age_sec": round(age_sec, 1) if age_sec is not None else None,
        "updated_utc": updated_utc,
        "uptime_sec": float(status.get("uptime_sec", 0.0)),
        "model_loaded": bool(status.get("model_loaded", False)),
        "strategy_loaded": bool(status.get("strategy_loaded", False)),
        "paper_engine": str(status.get("paper_engine") or "unknown"),
        "simulated_rtt_ms": int(status.get("simulated_rtt_ms", 10)),
        "events_processed": int(status.get("events_processed", 0)),
        "spot_events_processed": int(status.get("spot_events_processed", 0)),
        "reconnects": int(status.get("reconnects", 0)),
        "events_per_sec": float(telemetry[-1]["events_per_sec"]) if telemetry else 0.0,
        "feed_delay_p50_ms": float(status.get("feed_clock_skew_plus_net_p50_ms", 0.0)),
        "proc_p50_us": float(status.get("proc_p50_us", 0.0)),
        "proc_p99_us": float(status.get("proc_p99_us", 0.0)),
        "paper": {
            "equity_usd": float(paper.get("equity_usd", 25_000.0)),
            "initial_capital_usd": float(paper.get("initial_capital_usd", 25_000.0)),
            "session_net_pnl_usd": session_net,
            "cumulative_net_pnl_usd": cumulative_pnl,
            "max_drawdown_usd": float(paper.get("max_drawdown_usd", 0.0)),
            "fills_total": total_fills_live,
            "maker_fills": int(paper.get("maker_fills", 0)),
            "taker_fills": int(paper.get("taker_fills", 0)),
            "cancel_race_fills": int(paper.get("cancel_race_fills", 0)),
            "orders_submitted": int(paper.get("orders_submitted", 0)),
            "cancels_sent": int(paper.get("cancels_sent", 0)),
            "post_only_rejects": int(paper.get("post_only_rejects", 0)),
            "risk_rejects": int(paper.get("risk_rejects", 0)),
            "gross_volume_usd": float(paper.get("gross_volume_usd", 0.0)),
            "position_qty": float(paper.get("position_qty", 0.0)),
            "position_notional_usd": float(paper.get("position_notional_usd", 0.0)),
            "open_orders": int(paper.get("open_orders", 0)),
            "open_bid_px": paper.get("open_bid_px"),
            "open_ask_px": paper.get("open_ask_px"),
            "target_bid": float(paper.get("target_bid", 0.0)),
            "target_ask": float(paper.get("target_ask", 0.0)),
            "target_mid": float(paper.get("target_mid", 0.0)),
            "leader_mid": float(paper.get("leader_mid", 0.0)),
            "spread_bps": float(paper.get("spread_bps", 0.0)),
            "halted": bool(paper.get("halted", False)),
            "halt_reason": paper.get("halt_reason"),
        },
        "signals": {
            "alpha_bps": float(dec.get("alpha_bps", 0.0)),
            "hawkes_imb": float(dec.get("hawkes_imb", 0.0)),
            "toxic_prob": float(dec.get("toxic_prob", 0.0)),
            "tox_down_prob": float(dec.get("tox_down_prob", dec.get("toxic_prob", 0.0))),
            "tox_up_prob": float(dec.get("tox_up_prob", dec.get("toxic_prob", 0.0))),
            "toxic_pull": bool(dec.get("toxic_pull", False)),
            "toxic_shield_triggers": int(status.get("toxic_shield_triggers", 0)),
            "shadow_quotes_evaluated": int(status.get("shadow_quotes_evaluated", 0)),
        },
        "all_sessions": {
            "sessions_with_fills": session_count,
            "total_fills": len(stitched_fills),
            "maker_fills": maker_all,
            "cancel_race_fills": race_all,
            "total_volume_usd": total_notional_all,
            "pre_restart_snapshot": {
                "net_pnl_usd": float((pre_status.get("paper") or {}).get("net_pnl_usd", 0.0)),
                "fills_total": int((pre_status.get("paper") or {}).get("fills_total", 0)),
                "events_processed": int(pre_status.get("events_processed", 0)),
                "updated_utc": pre_status.get("updated_utc"),
            }
            if pre_status
            else None,
        },
        "fills_series": stitched_fills[-600:],
        "recent_fills": recent_fills,
        "telemetry_series": telemetry,
        "oos_benchmark": oos_summary,
    }


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Isonade Live Paper Monitor</title>
  <style>
    :root {
      --bg-canvas: #0b0f14;
      --bg-surface: #121821;
      --bg-elevated: #18202c;
      --border-subtle: #242f3f;
      --text-primary: #eef2f6;
      --text-secondary: #97a5b8;
      --text-muted: #6c7a8e;
      --accent-primary: #38bdf8;
      --positive: #22c55e;
      --negative: #ef4444;
      --warning: #f59e0b;
      --radius-sm: 6px;
      --radius-md: 10px;
      --radius-lg: 14px;
      --dur-fast: 120ms;
      --dur-med: 180ms;
      --ease-out: cubic-bezier(0.22, 1, 0.36, 1);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg-canvas);
      color: var(--text-primary);
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 13px;
      line-height: 1.45;
      -webkit-font-smoothing: antialiased;
    }
    .mono {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-variant-numeric: tabular-nums;
    }
    .wrap {
      max-width: 1320px;
      margin: 0 auto;
      padding: 20px 24px 36px;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 16px 20px;
      background: var(--bg-surface);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-lg);
    }
    .brand { display: flex; flex-direction: column; gap: 2px; }
    .brand-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
    h1 {
      margin: 0;
      font-size: 18px;
      font-weight: 600;
      letter-spacing: -0.01em;
    }
    .subtitle { color: var(--text-secondary); font-size: 12px; }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 3px 9px;
      border-radius: var(--radius-sm);
      border: 1px solid var(--border-subtle);
      background: var(--bg-elevated);
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--text-muted); }
    .pill.live { color: var(--positive); border-color: rgba(34, 197, 94, 0.35); }
    .pill.live .dot { background: var(--positive); }
    .pill.lagging { color: var(--warning); border-color: rgba(245, 158, 11, 0.35); }
    .pill.lagging .dot { background: var(--warning); }
    .pill.stale, .pill.offline { color: var(--negative); border-color: rgba(239, 68, 68, 0.35); }
    .pill.stale .dot, .pill.offline .dot { background: var(--negative); }
    .controls { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
    .btn {
      appearance: none;
      background: var(--bg-elevated);
      color: var(--text-primary);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-sm);
      padding: 6px 12px;
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
      transition: border-color var(--dur-fast) var(--ease-out), background-color var(--dur-fast) var(--ease-out);
    }
    .btn:hover { border-color: var(--accent-primary); background: #1e2837; }
    .btn.active { border-color: var(--accent-primary); color: var(--accent-primary); }
    .btn:focus-visible { outline: 2px solid var(--accent-primary); outline-offset: 2px; }
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
    }
    .card {
      background: var(--bg-surface);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      padding: 14px 16px;
    }
    .card-label {
      color: var(--text-secondary);
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      margin-bottom: 6px;
    }
    .card-value { font-size: 23px; font-weight: 600; line-height: 1.2; }
    .card-sub { color: var(--text-muted); font-size: 12px; margin-top: 4px; }
    .pos { color: var(--positive); }
    .neg { color: var(--negative); }
    .warn { color: var(--warning); }
    .info { color: var(--accent-primary); }
    .charts-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 16px;
    }
    .chart-card {
      background: var(--bg-surface);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      padding: 14px 16px 12px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .chart-head {
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      gap: 8px;
      flex-wrap: wrap;
    }
    .chart-title {
      font-size: 12px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--text-secondary);
    }
    .chart-meta { font-size: 12px; color: var(--text-muted); }
    svg.plot {
      width: 100%;
      height: 210px;
      display: block;
      background: #0e141c;
      border: 1px solid rgba(36, 47, 63, 0.7);
      border-radius: var(--radius-sm);
    }
    .strip {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
      gap: 12px;
    }
    .kv-list { display: grid; grid-template-columns: 1fr auto; gap: 6px 12px; margin-top: 6px; }
    .kv-k { color: var(--text-secondary); }
    .kv-v { text-align: right; }
    .table-card {
      background: var(--bg-surface);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      padding: 14px 16px;
    }
    .table-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 10px;
      flex-wrap: wrap;
      gap: 8px;
    }
    .table-scroll { overflow-x: auto; max-height: 360px; overflow-y: auto; }
    table { width: 100%; border-collapse: collapse; text-align: right; }
    th, td { padding: 7px 10px; border-bottom: 1px solid rgba(36, 47, 63, 0.75); white-space: nowrap; }
    th {
      position: sticky;
      top: 0;
      background: var(--bg-elevated);
      color: var(--text-secondary);
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    th:first-child, td:first-child { text-align: left; }
    .badge {
      display: inline-block;
      padding: 1px 6px;
      border-radius: 4px;
      font-size: 11px;
      font-weight: 600;
      background: var(--bg-elevated);
      border: 1px solid var(--border-subtle);
    }
    .badge.buy { color: var(--positive); border-color: rgba(34, 197, 94, 0.35); }
    .badge.sell { color: var(--negative); border-color: rgba(239, 68, 68, 0.35); }
    .badge.race { color: var(--warning); border-color: rgba(245, 158, 11, 0.35); }
    .empty-msg { color: var(--text-muted); font-size: 12px; padding: 18px 0; text-align: center; }
    @media (max-width: 900px) {
      .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .charts-grid { grid-template-columns: 1fr; }
      .wrap { padding: 14px; }
    }
    @media (max-width: 560px) {
      .kpi-grid { grid-template-columns: 1fr; }
    }
    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after { transition-duration: 0.01ms !important; }
    }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="brand">
        <div class="brand-row">
          <h1 id="titlePair">ETHUSDC V4 Paper Monitor</h1>
          <span id="healthPill" class="pill offline"><span class="dot"></span><span id="healthText">Loading</span></span>
          <span class="pill">$0 Public WS · No Live Keys</span>
        </div>
        <div class="subtitle" id="subLine">Connecting to live paper engine telemetry...</div>
      </div>
      <div class="controls">
        <button id="toggleAuto" class="btn active" type="button">Auto Refresh: 2s</button>
        <button id="refreshNow" class="btn" type="button">Refresh Now</button>
      </div>
    </header>

    <section class="kpi-grid">
      <div class="card">
        <div class="card-label">Combined Paper P&amp;L</div>
        <div class="card-value mono" id="kpiCumPnl">$0.00</div>
        <div class="card-sub mono" id="kpiSessPnl">Current session: $0.00</div>
      </div>
      <div class="card">
        <div class="card-label">Session Equity / DD</div>
        <div class="card-value mono" id="kpiEquity">$25,000.00</div>
        <div class="card-sub mono" id="kpiMaxDd">Max DD: $0.00</div>
      </div>
      <div class="card">
        <div class="card-label">Paper Fills (Maker / Race)</div>
        <div class="card-value mono" id="kpiFills">0</div>
        <div class="card-sub mono" id="kpiVolume">Total volume: $0</div>
      </div>
      <div class="card">
        <div class="card-label">Position &amp; Quotes</div>
        <div class="card-value mono" id="kpiPos">0.000 ETH</div>
        <div class="card-sub mono" id="kpiOrders">Open orders: 0 · Rejects: 0</div>
      </div>
      <div class="card">
        <div class="card-label">Market &amp; V4 Alpha</div>
        <div class="card-value mono" id="kpiMid">$0.00</div>
        <div class="card-sub mono" id="kpiAlpha">Alpha: 0.00 bps · Hawkes: 0.00</div>
      </div>
      <div class="card">
        <div class="card-label">Throughput &amp; Latency</div>
        <div class="card-value mono" id="kpiEvents">0</div>
        <div class="card-sub mono" id="kpiProc">Proc p50/p99: 0 / 0 µs</div>
      </div>
    </section>

    <section class="charts-grid">
      <div class="chart-card">
        <div class="chart-head">
          <span class="chart-title">Cumulative Paper P&amp;L ($) Across Fills</span>
          <span class="chart-meta mono" id="metaPnlChart">0 fills</span>
        </div>
        <svg id="chartPnl" class="plot" viewBox="0 0 600 210" preserveAspectRatio="none"></svg>
      </div>
      <div class="chart-card">
        <div class="chart-head">
          <span class="chart-title">Live Market Mid Price &amp; Fill Executions</span>
          <span class="chart-meta mono" id="metaPriceChart">0 samples</span>
        </div>
        <svg id="chartPrice" class="plot" viewBox="0 0 600 210" preserveAspectRatio="none"></svg>
      </div>
      <div class="chart-card">
        <div class="chart-head">
          <span class="chart-title">Inventory Position History (ETH)</span>
          <span class="chart-meta mono" id="metaPosChart">Mean-reversion around 0</span>
        </div>
        <svg id="chartPos" class="plot" viewBox="0 0 600 210" preserveAspectRatio="none"></svg>
      </div>
      <div class="chart-card">
        <div class="chart-head">
          <span class="chart-title">Live V4 ML Alpha (bps) &amp; Directional Toxicity</span>
          <span class="chart-meta mono" id="metaSigChart">
            <span class="info">● Alpha</span> · <span class="neg">● Tox↓</span> · <span class="pos">● Tox↑</span>
          </span>
        </div>
        <svg id="chartSig" class="plot" viewBox="0 0 600 210" preserveAspectRatio="none"></svg>
      </div>
    </section>

    <section class="strip">
      <div class="card">
        <div class="card-label">Live Engine Telemetry</div>
        <div class="kv-list mono" id="kvEngine"></div>
      </div>
      <div class="card">
        <div class="card-label">V4 Microstructure State</div>
        <div class="kv-list mono" id="kvSignals"></div>
      </div>
      <div class="card">
        <div class="card-label">Reference Sealed 72h OOS Benchmark</div>
        <div class="kv-list mono" id="kvOos"></div>
      </div>
    </section>

    <section class="table-card">
      <div class="table-head">
        <span class="chart-title">Recent Paper Fills (Newest First)</span>
        <span class="chart-meta mono" id="fillsSummary">No fills recorded yet</span>
      </div>
      <div class="table-scroll">
        <table>
          <thead>
            <tr>
              <th>Time (Local)</th>
              <th>Session</th>
              <th>Side</th>
              <th>Price ($)</th>
              <th>Qty</th>
              <th>Notional ($)</th>
              <th>Mode</th>
              <th>Pos After</th>
              <th>Session P&amp;L</th>
              <th>Combined P&amp;L</th>
            </tr>
          </thead>
          <tbody id="fillsBody">
            <tr><td colspan="10" class="empty-msg">Waiting for live fills...</td></tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>

  <script>
    const NS = "http://www.w3.org/2000/svg";
    let autoRefresh = true;
    let timer = null;

    function fmtUsd(v, sign = false) {
      const n = Number(v || 0);
      const s = Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      if (n < 0) return `-$${s}`;
      return sign && n > 0 ? `+$${s}` : `$${s}`;
    }

    function fmtNum(v, dec = 2) {
      let n = Number(v || 0);
      if (Math.abs(n) < 0.5 * Math.pow(10, -dec)) n = 0;
      return n.toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec });
    }

    function fmtTimeMs(ms) {
      if (!ms) return "--";
      const d = new Date(ms);
      if (Number.isNaN(d.getTime())) return "--";
      return d.toLocaleTimeString([], { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
    }

    function svgEl(tag, attrs = {}) {
      const el = document.createElementNS(NS, tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
      return el;
    }

    function renderLineChart(svgId, series, opts) {
      const svg = document.getElementById(svgId);
      while (svg.firstChild) svg.removeChild(svg.firstChild);
      const W = 600, H = 210, padL = 56, padR = 14, padT = 16, padB = 26;
      const plotW = W - padL - padR, plotH = H - padT - padB;

      if (!series || series.length === 0) {
        const txt = svgEl("text", { x: W / 2, y: H / 2, fill: "#6c7a8e", "font-size": 12, "text-anchor": "middle" });
        txt.textContent = opts.emptyText || "Waiting for data...";
        svg.appendChild(txt);
        return;
      }

      const vals = [];
      for (const s of series) for (const pt of s.points) vals.push(pt.y);
      if (opts.zeroLine) vals.push(0);
      let yMin = Math.min(...vals), yMax = Math.max(...vals);
      if (opts.fixedMin !== undefined) yMin = Math.min(yMin, opts.fixedMin);
      if (opts.fixedMax !== undefined) yMax = Math.max(yMax, opts.fixedMax);
      if (Math.abs(yMax - yMin) < 1e-9) { yMin -= 1; yMax += 1; }
      const padY = (yMax - yMin) * 0.08;
      if (opts.fixedMin === undefined) yMin -= padY;
      if (opts.fixedMax === undefined) yMax += padY;

      const xMin = opts.xMin !== undefined ? opts.xMin : 0;
      const xMax = opts.xMax !== undefined ? opts.xMax : Math.max(1, series[0].points.length - 1);
      const xSpan = Math.max(1e-6, xMax - xMin);
      const mapX = (x) => padL + ((x - xMin) / xSpan) * plotW;
      const mapY = (y) => padT + (1 - (y - yMin) / (yMax - yMin)) * plotH;

      for (let g = 0; g <= 4; g++) {
        const frac = g / 4;
        const gy = padT + frac * plotH;
        const val = yMax - frac * (yMax - yMin);
        svg.appendChild(svgEl("line", { x1: padL, y1: gy, x2: W - padR, y2: gy, stroke: "#1d2735", "stroke-width": 1 }));
        const lbl = svgEl("text", { x: padL - 6, y: gy + 4, fill: "#6c7a8e", "font-size": 10, "text-anchor": "end", class: "mono" });
        const cleanVal = Math.abs(val) < 1e-6 ? 0 : val;
        lbl.textContent = opts.yFmt ? opts.yFmt(cleanVal) : fmtNum(cleanVal, 2);
        svg.appendChild(lbl);
      }

      if (opts.zeroLine && yMin <= 0 && yMax >= 0) {
        const zy = mapY(0);
        svg.appendChild(svgEl("line", { x1: padL, y1: zy, x2: W - padR, y2: zy, stroke: "#475569", "stroke-width": 1, "stroke-dasharray": "4 4" }));
      }

      for (const s of series) {
        if (s.points.length === 0) continue;
        if (s.kind === "scatter") {
          for (const pt of s.points) {
            svg.appendChild(svgEl("circle", {
              cx: mapX(pt.x), cy: mapY(pt.y), r: 3.2,
              fill: pt.color || s.color, stroke: "#0b0f14", "stroke-width": 1
            }));
          }
          continue;
        }
        const dParts = s.points.map((pt, idx) => `${idx === 0 ? "M" : "L"}${mapX(pt.x).toFixed(1)},${mapY(pt.y).toFixed(1)}`);
        if (s.area && s.points.length > 1) {
          const baseY = opts.zeroLine ? mapY(Math.max(yMin, Math.min(yMax, 0))) : (padT + plotH);
          const areaD = `${dParts.join(" ")} L${mapX(s.points[s.points.length - 1].x).toFixed(1)},${baseY.toFixed(1)} L${mapX(s.points[0].x).toFixed(1)},${baseY.toFixed(1)} Z`;
          svg.appendChild(svgEl("path", { d: areaD, fill: s.areaColor || "rgba(56,189,248,0.12)" }));
        }
        svg.appendChild(svgEl("path", { d: dParts.join(" "), fill: "none", stroke: s.color, "stroke-width": s.width || 1.8 }));
        if (s.points.length === 1) {
          svg.appendChild(svgEl("circle", { cx: mapX(s.points[0].x), cy: mapY(s.points[0].y), r: 3.5, fill: s.color }));
        }
      }

      if (opts.xLeftLabel) {
        const xl = svgEl("text", { x: padL, y: H - 7, fill: "#6c7a8e", "font-size": 10, class: "mono" });
        xl.textContent = opts.xLeftLabel;
        svg.appendChild(xl);
      }
      if (opts.xRightLabel) {
        const xr = svgEl("text", { x: W - padR, y: H - 7, fill: "#6c7a8e", "font-size": 10, "text-anchor": "end", class: "mono" });
        xr.textContent = opts.xRightLabel;
        svg.appendChild(xr);
      }
    }

    function setKvList(id, rows) {
      const root = document.getElementById(id);
      while (root.firstChild) root.removeChild(root.firstChild);
      for (const [k, v, cls] of rows) {
        const dk = document.createElement("div");
        dk.className = "kv-k";
        dk.textContent = k;
        const dv = document.createElement("div");
        dv.className = "kv-v" + (cls ? " " + cls : "");
        dv.textContent = v;
        root.appendChild(dk);
        root.appendChild(dv);
      }
    }

    function updateDashboard(d) {
      const p = d.paper || {};
      const sig = d.signals || {};
      const all = d.all_sessions || {};

      document.getElementById("titlePair").textContent = `${d.target_symbol} V4 Live Paper Monitor`;
      const pill = document.getElementById("healthPill");
      pill.className = `pill ${d.health}`;
      const ageTxt = d.status_age_sec !== null ? `${d.status_age_sec.toFixed(1)}s ago` : "no file";
      document.getElementById("healthText").textContent = `${d.health} (${ageTxt})`;

      const spotTxt = d.spot_symbol ? ` + Spot ${d.spot_symbol}` : "";
      document.getElementById("subLine").textContent =
        `Target ${d.target_symbol} · Leader ${d.leader_symbol}${spotTxt} · Engine: ${d.paper_engine} · Model: ${d.model_loaded ? "28-feat V4" : "none"} · Reconnects: ${d.reconnects}`;

      const cumEl = document.getElementById("kpiCumPnl");
      cumEl.textContent = fmtUsd(p.cumulative_net_pnl_usd, true);
      cumEl.className = `card-value mono ${p.cumulative_net_pnl_usd >= 0 ? "pos" : "neg"}`;
      document.getElementById("kpiSessPnl").textContent =
        `Current session: ${fmtUsd(p.session_net_pnl_usd, true)} (${Math.round(d.uptime_sec / 60)}m up)`;

      document.getElementById("kpiEquity").textContent = fmtUsd(p.equity_usd);
      document.getElementById("kpiMaxDd").textContent = `Session Max DD: ${fmtUsd(p.max_drawdown_usd)}`;

      document.getElementById("kpiFills").textContent = `${all.total_fills || 0} fills`;
      document.getElementById("kpiVolume").textContent =
        `${p.fills_total || 0} sess · $${Math.round(all.total_volume_usd || 0).toLocaleString()} vol · Maker ${all.maker_fills || 0} · Race ${all.cancel_race_fills || 0}`;

      const posEl = document.getElementById("kpiPos");
      posEl.textContent = `${fmtNum(p.position_qty, 3)} ETH`;
      document.getElementById("kpiOrders").textContent =
        `Notional ${fmtUsd(p.position_notional_usd)} · Open: ${p.open_orders || 0} · Rejects: ${p.post_only_rejects || 0}/${p.risk_rejects || 0}`;

      document.getElementById("kpiMid").textContent = `$${fmtNum(p.target_mid, 2)}`;
      document.getElementById("kpiAlpha").textContent =
        `Spread ${fmtNum(p.spread_bps, 2)} bps · Alpha ${fmtNum(sig.alpha_bps, 2)} bps · Hawkes ${fmtNum(sig.hawkes_imb, 2)}`;

      document.getElementById("kpiEvents").textContent = Number(d.events_processed || 0).toLocaleString();
      document.getElementById("kpiProc").textContent =
        `${fmtNum(d.events_per_sec, 0)}/s · Proc p50/p99: ${fmtNum(d.proc_p50_us, 1)}/${fmtNum(d.proc_p99_us, 1)} µs`;

      // Chart 1: Cumulative P&L across fills
      const fills = d.fills_series || [];
      const pnlPts = fills.map((f, i) => ({ x: i, y: f.cumulative_pnl_usd }));
      const pnlLast = pnlPts.length ? pnlPts[pnlPts.length - 1].y : 0;
      document.getElementById("metaPnlChart").textContent = `${fills.length} fills · ${all.sessions_with_fills || 0} session(s)`;
      renderLineChart("chartPnl", [
        { points: pnlPts, color: pnlLast >= 0 ? "#22c55e" : "#ef4444", area: true, areaColor: pnlLast >= 0 ? "rgba(34,197,94,0.14)" : "rgba(239,68,68,0.14)" }
      ], {
        zeroLine: true,
        yFmt: (v) => fmtUsd(v, true),
        xLeftLabel: fills.length ? `#1 (${fmtTimeMs(fills[0].ts_ms)})` : "",
        xRightLabel: fills.length ? `#${fills.length} (${fmtTimeMs(fills[fills.length - 1].ts_ms)})` : "",
        emptyText: "Waiting for first simulated fill..."
      });

      // Chart 2: Live price + fill scatter markers
      const tel = d.telemetry_series || [];
      const pricePts = tel.map((pt, i) => ({ x: i, y: pt.target_mid }));
      const xMinTel = 0, xMaxTel = Math.max(1, tel.length - 1);
      const tStart = tel.length ? tel[0].wall_ms : 0;
      const tEnd = tel.length ? tel[tel.length - 1].wall_ms : 1;
      const fillMarkers = [];
      if (tel.length > 1 && tEnd > tStart) {
        for (const f of fills) {
          if (f.ts_ms >= tStart && f.ts_ms <= tEnd) {
            const frac = (f.ts_ms - tStart) / (tEnd - tStart);
            fillMarkers.push({ x: frac * xMaxTel, y: f.price_usd, color: f.side === "Buy" ? "#22c55e" : "#ef4444" });
          }
        }
      }
      document.getElementById("metaPriceChart").textContent = `${tel.length} ticks · Leader $${fmtNum(p.leader_mid, 2)}`;
      renderLineChart("chartPrice", [
        { points: pricePts, color: "#38bdf8", area: true, areaColor: "rgba(56,189,248,0.08)" },
        { points: fillMarkers, kind: "scatter", color: "#22c55e" }
      ], {
        xMin: xMinTel, xMax: xMaxTel,
        yFmt: (v) => `$${v.toFixed(2)}`,
        xLeftLabel: tel.length ? fmtTimeMs(tStart) : "",
        xRightLabel: tel.length ? fmtTimeMs(tEnd) : "",
        emptyText: "Sampling live WebSocket prices..."
      });

      // Chart 3: Inventory across fills
      const posPts = fills.map((f, i) => ({ x: i, y: f.position_after }));
      document.getElementById("metaPosChart").textContent = `Current: ${Number(p.position_qty || 0).toFixed(3)}`;
      renderLineChart("chartPos", [
        { points: posPts, color: "#38bdf8", area: true, areaColor: "rgba(56,189,248,0.12)" }
      ], {
        zeroLine: true,
        yFmt: (v) => v.toFixed(2),
        xLeftLabel: fills.length ? `Fill #1` : "",
        xRightLabel: fills.length ? `Fill #${fills.length}` : "",
        emptyText: "Flat inventory (no fills yet)..."
      });

      // Chart 4: Alpha & directional toxicity
      const alphaPts = tel.map((pt, i) => ({ x: i, y: pt.alpha_bps }));
      const toxDPts = tel.map((pt, i) => ({ x: i, y: pt.tox_down_prob }));
      const toxUPts = tel.map((pt, i) => ({ x: i, y: pt.tox_up_prob }));
      const sigMeta = document.getElementById("metaSigChart");
      while (sigMeta.firstChild) sigMeta.removeChild(sigMeta.firstChild);
      for (const [txt, cls] of [
        [`Alpha ${fmtNum(sig.alpha_bps, 2)}`, "info"],
        [` · Tox↓ ${fmtNum(sig.tox_down_prob, 2)}`, "neg"],
        [` · Tox↑ ${fmtNum(sig.tox_up_prob, 2)}`, "pos"],
        [` · pull=${sig.toxic_pull ? "YES" : "NO"}`, ""],
      ]) {
        const sp = document.createElement("span");
        if (cls) sp.className = cls;
        sp.textContent = txt;
        sigMeta.appendChild(sp);
      }
      renderLineChart("chartSig", [
        { points: alphaPts, color: "#38bdf8", width: 1.6 },
        { points: toxDPts, color: "#ef4444", width: 1.2 },
        { points: toxUPts, color: "#22c55e", width: 1.2 }
      ], {
        zeroLine: true,
        yFmt: (v) => fmtNum(v, 2),
        xLeftLabel: tel.length ? fmtTimeMs(tStart) : "",
        xRightLabel: tel.length ? fmtTimeMs(tEnd) : "",
        emptyText: "Waiting for V4 model telemetry..."
      });

      // Detail key-value cards
      setKvList("kvEngine", [
        ["Status", d.health.toUpperCase(), d.health === "live" ? "pos" : "warn"],
        ["Halted", p.halted ? String(p.halt_reason || "YES") : "No (Active)", p.halted ? "neg" : "pos"],
        ["Target Bid / Ask", `${fmtNum(p.target_bid, 2)} / ${fmtNum(p.target_ask, 2)}`],
        ["Spot Events", Number(d.spot_events_processed || 0).toLocaleString()],
        ["Feed Delay (p50)", `${fmtNum(d.feed_delay_p50_ms, 0)} ms (incl. clock skew)`],
        ["Sim RTT Modeled", `${d.simulated_rtt_ms} ms (${d.simulated_rtt_ms / 2}ms 1-way)`],
        ["Pre-Restart Session", all.pre_restart_snapshot ? `${fmtUsd(all.pre_restart_snapshot.net_pnl_usd, true)} (${all.pre_restart_snapshot.fills_total} fills)` : "None"]
      ]);

      setKvList("kvSignals", [
        ["V4 Blended Alpha", `${Number(sig.alpha_bps || 0).toFixed(3)} bps`, (sig.alpha_bps || 0) >= 0 ? "pos" : "neg"],
        ["Hawkes Imbalance", `${Number(sig.hawkes_imb || 0).toFixed(3)}`],
        ["Tox Down Prob", `${fmtNum((sig.tox_down_prob || 0) * 100, 1)}%`],
        ["Tox Up Prob", `${fmtNum((sig.tox_up_prob || 0) * 100, 1)}%`],
        ["Toxic Shield Pull", sig.toxic_pull ? "ACTIVE" : "Clear", sig.toxic_pull ? "warn" : "pos"],
        ["Shield Triggers", `${Number(sig.toxic_shield_triggers || 0).toLocaleString()} / ${Number(sig.shadow_quotes_evaluated || 0).toLocaleString()}`],
        ["Cancels Sent", `${Number(p.cancels_sent || 0).toLocaleString()}`]
      ]);

      const oos = d.oos_benchmark;
      setKvList("kvOos", oos ? [
        ["72h OOS Net P&L (0/4 bps)", fmtUsd(oos.net_pnl_usd, true), oos.net_pnl_usd >= 0 ? "pos" : "neg"],
        ["OOS Sharpe (1m ann)", fmtNum(oos.sharpe_ann_1min, 2)],
        ["OOS Max Drawdown", fmtUsd(oos.max_drawdown_usd)],
        ["OOS 2s Net Markout", `${Number(oos.mean_net_markout_2s_bps).toFixed(3)} bps`, "pos"],
        ["OOS Fills (72h)", String(oos.fills_total)],
        ["VIP0 2.0/5.5 bps OOS", oos.vip0_net_pnl_usd !== null ? `${fmtUsd(oos.vip0_net_pnl_usd, true)} (Sh ${fmtNum(oos.vip0_sharpe, 2)})` : "N/A", "pos"]
      ] : [["Benchmark", "Not loaded"]]);

      // Fills table
      const tbody = document.getElementById("fillsBody");
      while (tbody.firstChild) tbody.removeChild(tbody.firstChild);
      const recent = d.recent_fills || [];
      document.getElementById("fillsSummary").textContent = `Showing latest ${recent.length} of ${all.total_fills || 0} fills`;
      if (recent.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 10;
        td.className = "empty-msg";
        td.textContent = "Waiting for live fills...";
        tr.appendChild(td);
        tbody.appendChild(tr);
      } else {
        for (const f of recent) {
          const tr = document.createElement("tr");
          tr.className = "mono";
          const cols = [
            fmtTimeMs(f.ts_ms),
            `S${f.session}`,
            f.side,
            fmtNum(f.price_usd, 2),
            Number(f.qty).toFixed(3),
            fmtUsd(f.notional_usd),
            f.during_cancel_race ? "Maker (Race)" : (f.is_maker ? "Maker" : "Taker"),
            Number(f.position_after).toFixed(3),
            fmtUsd(f.session_pnl_usd, true),
            fmtUsd(f.cumulative_pnl_usd, true),
          ];
          cols.forEach((val, idx) => {
            const td = document.createElement("td");
            if (idx === 2) {
              const span = document.createElement("span");
              span.className = `badge ${f.side === "Buy" ? "buy" : "sell"}`;
              span.textContent = val;
              td.appendChild(span);
            } else if (idx === 6 && f.during_cancel_race) {
              const span = document.createElement("span");
              span.className = "badge race";
              span.textContent = val;
              td.appendChild(span);
            } else {
              td.textContent = val;
              if (idx >= 8) td.className = (idx === 8 ? f.session_pnl_usd : f.cumulative_pnl_usd) >= 0 ? "pos" : "neg";
            }
            tr.appendChild(td);
          });
          tbody.appendChild(tr);
        }
      }
    }

    async function fetchStatus() {
      try {
        const res = await fetch("/api/dashboard", { cache: "no-store" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        updateDashboard(data);
      } catch (err) {
        document.getElementById("subLine").textContent = `Dashboard poll error: ${err}`;
      }
    }

    document.getElementById("refreshNow").addEventListener("click", fetchStatus);
    document.getElementById("toggleAuto").addEventListener("click", () => {
      autoRefresh = !autoRefresh;
      const btn = document.getElementById("toggleAuto");
      btn.textContent = autoRefresh ? "Auto Refresh: 2s" : "Auto Refresh: Paused";
      btn.classList.toggle("active", autoRefresh);
    });

    fetchStatus();
    timer = setInterval(() => { if (autoRefresh) fetchStatus(); }, 2000);
  </script>
</body>
</html>
"""


def make_handler(
    target_symbol: str,
    live_dir: Path,
    proofs_dir: Path,
    sampler: TelemetrySampler,
) -> type[BaseHTTPRequestHandler]:
    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/api/dashboard":
                payload = build_dashboard_payload(
                    target_symbol=target_symbol,
                    live_dir=live_dir,
                    proofs_dir=proofs_dir,
                    sampler=sampler,
                )
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                self._send(HTTPStatus.OK, body, "application/json; charset=utf-8")
                return
            if path == "/healthz":
                self._send(HTTPStatus.OK, b'{"ok":true}', "application/json; charset=utf-8")
                return
            self._send(HTTPStatus.NOT_FOUND, b"Not found", "text/plain; charset=utf-8")

    return DashboardHandler


def run_dashboard_server(
    target_symbol: str = "ethusdc",
    host: str = "127.0.0.1",
    port: int = 8787,
    live_dir: Path = Path(".research-output/live"),
    proofs_dir: Path = Path("proofs"),
    poll_sec: float = 2.0,
) -> None:
    key = target_symbol.lower()
    sampler = TelemetrySampler(
        status_path=live_dir / f"{key}_status.json",
        history_path=live_dir / f"{key}_telemetry_history.jsonl",
        poll_sec=poll_sec,
    )
    sampler.start()
    server = ThreadingHTTPServer(
        (host, port),
        make_handler(key, live_dir, proofs_dir, sampler),
    )

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    print(f"Isonade live dashboard serving {key.upper()} at http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    finally:
        sampler.stop()
        server.server_close()


def main() -> None:
    p = argparse.ArgumentParser(description="Isonade read-only local live paper dashboard")
    p.add_argument("--target", default="ethusdc")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--live-dir", type=Path, default=Path(".research-output/live"))
    p.add_argument("--proofs-dir", type=Path, default=Path("proofs"))
    p.add_argument("--poll-sec", type=float, default=2.0)
    args = p.parse_args()
    run_dashboard_server(
        target_symbol=args.target,
        host=args.host,
        port=args.port,
        live_dir=args.live_dir,
        proofs_dir=args.proofs_dir,
        poll_sec=args.poll_sec,
    )


if __name__ == "__main__":
    main()
