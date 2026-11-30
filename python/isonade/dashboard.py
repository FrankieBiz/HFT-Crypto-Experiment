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
  <meta name="description" content="Isonade market data and simulated execution monitor" />
  <title>Isonade Live Paper Monitor</title>
  <style>
    :root {
      color-scheme: dark;
      --bg-canvas: #101317;
      --bg-surface: #171c22;
      --bg-elevated: #202730;
      --border-subtle: #303944;
      --text-primary: #edf1f5;
      --text-secondary: #b6c0cb;
      --text-muted: #929fac;
      --accent-primary: #efbd7d;
      --positive: #75d6aa;
      --negative: #f19191;
      --warning: #efce83;
      --s1: 4px;
      --s2: 8px;
      --s3: 12px;
      --s4: 16px;
      --s5: 24px;
      --s6: 32px;
      --radius-sm: 4px;
      --radius-md: 8px;
      --radius-lg: 12px;
      --dur-fast: 120ms;
      --ease-out: cubic-bezier(0.22, 1, 0.36, 1);
    }
    *, *::before, *::after { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg-canvas);
      color: var(--text-primary);
      font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
      -webkit-font-smoothing: antialiased;
    }
    a { color: inherit; text-decoration: none; }
    h1, h2, h3, p, dl, dd { margin: 0; }
    h1 { font-size: 36px; font-weight: 680; line-height: 1.05; letter-spacing: -.045em; }
    h2 { font-size: 20px; font-weight: 650; letter-spacing: -.025em; }
    h3 { font-size: 16px; font-weight: 630; letter-spacing: -.018em; }
    .mono {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-variant-numeric: tabular-nums;
    }
    .muted { color: var(--text-muted); }
    .pos { color: var(--positive); }
    .neg { color: var(--negative); }
    .warn { color: var(--warning); }
    .info { color: var(--accent-primary); }
    .container { width: min(100%, 1440px); margin-inline: auto; padding-inline: var(--s6); }
    .skip-link { position: absolute; inset-block-start: var(--s2); inset-inline-start: var(--s2); }
    .skip-link:not(:focus) { clip-path: inset(50%); }
    :focus-visible { outline: 2px solid var(--accent-primary); outline-offset: 3px; }
    .masthead { border-bottom: 1px solid var(--border-subtle); background: var(--bg-surface); }
    .masthead-inner { display: flex; align-items: center; gap: var(--s6); min-height: 64px; }
    .wordmark { display: inline-flex; align-items: center; gap: var(--s2); font-size: 20px; font-weight: 690; letter-spacing: -.035em; }
    .mark {
      display: grid;
      place-items: center;
      width: 32px;
      height: 32px;
      border: 1px solid var(--accent-primary);
      border-radius: var(--radius-md);
      color: var(--accent-primary);
      font: 650 16px ui-monospace, monospace;
    }
    .nav { display: flex; align-items: center; gap: var(--s5); }
    .nav a { display: inline-flex; align-items: center; min-height: 44px; color: var(--text-secondary); }
    .feed { display: flex; align-items: center; gap: var(--s3); margin-inline-start: auto; }
    .pill { display: inline-flex; align-items: center; gap: var(--s2); color: var(--text-secondary); font-weight: 600; white-space: nowrap; }
    .dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; }
    .pill.live { color: var(--positive); }
    .pill.lagging { color: var(--warning); }
    .pill.stale, .pill.offline, .pill.error { color: var(--negative); }
    .feed-age { font-size: 12px; white-space: nowrap; }
    main.container { display: grid; gap: var(--s5); padding-block: var(--s6); }
    main > section { min-width: 0; }
    .page-heading, .panel-heading, .section-heading {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: var(--s3);
      flex-wrap: wrap;
    }
    .page-heading { align-items: end; margin-block-end: var(--s5); }
    .instrument { display: grid; gap: var(--s2); }
    .instrument-title { display: flex; gap: var(--s3); align-items: center; flex-wrap: wrap; }
    .mode {
      color: var(--accent-primary);
      border: 1px solid color-mix(in srgb, var(--accent-primary) 35%, transparent);
      padding: var(--s1) var(--s2);
      border-radius: var(--radius-sm);
      font-size: 12px;
      font-weight: 620;
    }
    .controls { display: flex; gap: var(--s2); flex-wrap: wrap; }
    .btn {
      min-height: 36px;
      padding: var(--s1) var(--s3);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      background: var(--bg-elevated);
      color: var(--text-primary);
      font: inherit;
      font-size: 12px;
      font-weight: 620;
      cursor: pointer;
      transition: background-color var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out);
    }
    .btn[aria-pressed="true"] { color: var(--accent-primary); border-color: color-mix(in srgb, var(--accent-primary) 55%, var(--border-subtle)); }
    .btn:active { background: var(--bg-canvas); }
    @media (hover: hover) and (pointer: fine) {
      .btn:hover { border-color: var(--accent-primary); }
      .nav a:hover { color: var(--text-primary); }
    }
    .notice {
      margin-block-end: var(--s4);
      padding: var(--s3) var(--s4);
      background: var(--bg-surface);
      border-inline-start: 2px solid var(--warning);
      border-radius: var(--radius-sm);
      color: var(--text-primary);
    }
    .overview-grid {
      display: grid;
      grid-template-columns: minmax(0, 2.05fr) minmax(0, 1fr);
      background: var(--bg-surface);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-lg);
    }
    .panel { min-width: 0; padding: var(--s5); }
    .performance { border-inline-start: 1px solid var(--border-subtle); }
    .range-group { display: flex; gap: var(--s1); }
    .range-group .btn { padding-inline: var(--s2); min-width: 44px; }
    .figure { font-size: clamp(24px, 3.4vw, 36px); font-weight: 600; line-height: 1.15; letter-spacing: -.05em; }
    .market-data, .performance-data { display: grid; gap: var(--s1); margin-block-start: var(--s3); }
    .panel-meta { color: var(--text-muted); font-size: 12px; }
    .plot { display: block; width: 100%; height: 200px; margin-block-start: var(--s2); font: 11px ui-monospace, monospace; }
    .market .plot { height: clamp(215px, 23vw, 312px); }
    .performance .plot { height: 144px; }
    .chart-axis { fill: var(--text-muted); }
    .chart-gridline { stroke: var(--border-subtle); }
    .chart-baseline { stroke: var(--text-muted); stroke-opacity: .55; stroke-dasharray: 4 4; }
    .chart-empty { fill: var(--text-secondary); font: 12px system-ui, sans-serif; }
    .legend { display: flex; flex-wrap: wrap; align-items: center; gap: var(--s2) var(--s4); color: var(--text-secondary); font-size: 12px; }
    .legend span { display: inline-flex; align-items: center; gap: var(--s1); }
    .legend-key { display: inline-block; width: 12px; height: 2px; background: currentColor; }
    .legend-key.buy { width: 7px; height: 7px; transform: rotate(45deg); }
    .legend-key.sell { width: 8px; height: 8px; border-radius: 50%; }
    .legend-note { margin-inline-start: auto; }
    .session-stats { display: grid; gap: var(--s2); margin-block-start: var(--s3); }
    .session-stats div { display: flex; justify-content: space-between; gap: var(--s2); padding-block-start: var(--s2); border-top: 1px solid var(--border-subtle); }
    .session-stats dt { color: var(--text-secondary); }
    .session-stats dd { text-align: end; }
    .metric-strip {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      margin-block-start: var(--s3);
      background: var(--bg-surface);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
    }
    .metric-strip > div { padding: var(--s4) var(--s5); min-width: 0; display: grid; gap: var(--s1); align-content: start; }
    .metric-strip > div + div { border-inline-start: 1px solid var(--border-subtle); }
    .metric-strip dt { color: var(--text-secondary); }
    .metric-value { font-size: 20px; font-weight: 600; line-height: 1.2; letter-spacing: -.04em; }
    .surface { border: 1px solid var(--border-subtle); border-radius: var(--radius-lg); background: var(--bg-surface); }
    .section-heading { padding: var(--s4) var(--s5); }
    .table-scroll { overflow: auto; max-height: 360px; }
    .table-scroll:focus-visible { outline-offset: -2px; }
    table { width: 100%; border-collapse: collapse; text-align: right; }
    th, td { padding: var(--s2) var(--s3); border-top: 1px solid var(--border-subtle); white-space: nowrap; }
    th { position: sticky; top: 0; background: var(--bg-elevated); color: var(--text-secondary); font-size: 12px; font-weight: 620; }
    td { font-size: 12px; }
    th:first-child, td:first-child { text-align: left; padding-inline-start: var(--s5); }
    th:last-child, td:last-child { padding-inline-end: var(--s5); }
    tbody tr:nth-child(even) { background: color-mix(in srgb, var(--bg-elevated) 35%, var(--bg-surface)); }
    .badge { font-weight: 650; }
    .badge.buy { color: var(--positive); }
    .badge.sell { color: var(--negative); }
    td.empty-msg { padding: var(--s5); text-align: center; color: var(--text-muted); }
    .analysis-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1.35fr);
      gap: var(--s4);
      margin-block-start: var(--s3);
    }
    .detail-grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: var(--s4);
      margin-block-start: var(--s4);
    }
    .kv-list { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: var(--s2) var(--s3); margin-block-start: var(--s3); font-size: 12px; }
    .kv-list > div { display: grid; grid-template-columns: subgrid; grid-column: 1 / -1; }
    .kv-k { color: var(--text-secondary); }
    .kv-v { text-align: end; }
    @media (max-width: 1100px) {
      .detail-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    @media (max-width: 850px) {
      .container { padding-inline: var(--s4); }
      .overview-grid, .analysis-grid { grid-template-columns: minmax(0, 1fr); }
      .performance { border-inline-start: 0; border-block-start: 1px solid var(--border-subtle); }
      .panel, .section-heading, .metric-strip > div { padding-inline: var(--s4); }
    }
    @media (max-width: 580px) {
      .masthead-inner { flex-wrap: wrap; column-gap: var(--s4); row-gap: 0; padding-block-start: var(--s2); }
      .nav { order: 1; width: 100%; }
      .feed { gap: var(--s2); }
      main.container { gap: var(--s4); padding-block: var(--s5); }
      .page-heading { margin-block-end: var(--s4); }
      .btn { min-height: 44px; }
      .metric-strip, .detail-grid { grid-template-columns: minmax(0, 1fr); }
      .metric-strip > div + div { border-inline-start: 0; border-block-start: 1px solid var(--border-subtle); }
      .legend-note { margin-inline-start: 0; }
    }
    @media (prefers-reduced-motion: reduce) {
      .btn { transition: none; }
    }
  </style>
</head>
<body>
  <a class="skip-link btn" href="#overview">Skip to dashboard</a>
  <header class="masthead">
    <div class="container masthead-inner">
      <a class="wordmark" href="#overview"><span class="mark" aria-hidden="true">I</span>Isonade</a>
      <nav class="nav" aria-label="Dashboard">
        <a href="#overview">Overview</a>
        <a href="#fills">Fills</a>
        <a href="#diagnostics">Diagnostics</a>
      </nav>
      <div class="feed">
        <span id="healthPill" class="pill" role="status"><span class="dot" aria-hidden="true"></span><span id="healthText">Connecting</span></span>
        <span id="feedAge" class="feed-age muted mono"></span>
      </div>
    </div>
  </header>

  <main class="container">
    <section id="overview" aria-labelledby="titlePair">
      <div class="page-heading">
        <div class="instrument">
          <div class="instrument-title">
            <h1 id="titlePair">ETHUSDC</h1>
            <span class="mode">Paper trading</span>
          </div>
          <p id="subLine" class="muted">Connecting to the paper simulator…</p>
        </div>
        <div class="controls">
          <button id="toggleAuto" class="btn" type="button" aria-pressed="true">Auto refresh (2s)</button>
          <button id="refreshNow" class="btn" type="button">Refresh now</button>
        </div>
      </div>
      <p id="statusNotice" class="notice" role="status" hidden></p>
      <div class="overview-grid">
        <article class="panel market" aria-labelledby="marketTitle">
          <div class="panel-heading">
            <h2 id="marketTitle">Market price</h2>
            <div id="marketRange" class="range-group" role="group" aria-label="Market price time range">
              <button class="btn" type="button" data-minutes="5" aria-label="Last 5 minutes" aria-pressed="false">5m</button>
              <button class="btn" type="button" data-minutes="15" aria-label="Last 15 minutes" aria-pressed="true">15m</button>
              <button class="btn" type="button" data-minutes="60" aria-label="Last 60 minutes" aria-pressed="false">1h</button>
            </div>
          </div>
          <div class="market-data">
            <div id="kpiMid" class="figure mono">—</div>
            <div id="kpiAlpha" class="panel-meta">Waiting for market quotes</div>
          </div>
          <svg id="chartPrice" class="plot" role="img" aria-label="Market midpoint in US dollars with simulated fill prices"></svg>
          <div class="legend">
            <span><i class="legend-key info" aria-hidden="true"></i>Mid price</span>
            <span><i class="legend-key buy pos" aria-hidden="true"></i>Simulated buy</span>
            <span><i class="legend-key sell neg" aria-hidden="true"></i>Simulated sell</span>
            <span id="metaPriceChart" class="legend-note panel-meta mono"></span>
          </div>
        </article>
        <article class="panel performance" aria-labelledby="pnlTitle">
          <h2 id="pnlTitle">Paper performance</h2>
          <div class="performance-data">
            <div id="kpiCumPnl" class="figure mono">—</div>
            <div class="panel-meta">Cumulative simulated P&amp;L</div>
          </div>
          <svg id="chartPnl" class="plot" role="img" aria-label="Cumulative simulated P and L across fills"></svg>
          <div id="metaPnlChart" class="panel-meta mono"></div>
          <dl class="session-stats">
            <div><dt>Session P&amp;L</dt><dd class="mono" id="kpiSessPnl">—</dd></div>
            <div><dt>Session equity</dt><dd class="mono" id="kpiEquity">—</dd></div>
            <div><dt>Max drawdown</dt><dd class="mono" id="kpiMaxDd">—</dd></div>
          </dl>
        </article>
      </div>
      <dl class="metric-strip">
        <div><dt>Simulated position</dt><dd class="metric-value mono" id="kpiPos">—</dd><dd class="panel-meta" id="kpiOrders"></dd></div>
        <div><dt>Recorded fills</dt><dd class="metric-value mono" id="kpiFills">—</dd><dd class="panel-meta" id="kpiVolume"></dd></div>
        <div><dt>Market events this session</dt><dd class="metric-value mono" id="kpiEvents">—</dd><dd class="panel-meta" id="kpiProc"></dd></div>
      </dl>
    </section>

    <section id="fills" class="surface" aria-labelledby="fillsTitle">
      <div class="section-heading">
        <h2 id="fillsTitle">Recent simulated fills</h2>
        <span id="fillsSummary" class="panel-meta mono">Waiting for execution history</span>
      </div>
      <div class="table-scroll" role="region" aria-labelledby="fillsTitle" tabindex="0">
        <table>
          <thead>
            <tr>
              <th scope="col">Time (local)</th>
              <th scope="col">Session</th>
              <th scope="col">Side</th>
              <th scope="col">Price ($)</th>
              <th scope="col">Quantity</th>
              <th scope="col">Notional ($)</th>
              <th scope="col">Liquidity</th>
              <th scope="col">Position after</th>
              <th scope="col">Session P&amp;L</th>
              <th scope="col">Cumulative P&amp;L</th>
            </tr>
          </thead>
          <tbody id="fillsBody">
            <tr><td colspan="10" class="empty-msg">Waiting for simulated fills…</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <section id="diagnostics" aria-labelledby="diagnosticsTitle">
      <h2 id="diagnosticsTitle">Diagnostics</h2>
      <div class="analysis-grid">
        <article class="panel surface" aria-labelledby="positionTitle">
          <div class="panel-heading">
            <h3 id="positionTitle">Position after each fill</h3>
            <span class="panel-meta mono" id="metaPosChart"></span>
          </div>
          <svg id="chartPos" class="plot" role="img" aria-label="Simulated position size after each fill"></svg>
        </article>
        <article class="panel surface" aria-labelledby="signalTitle">
          <div class="panel-heading">
            <h3 id="signalTitle">V4 model signals</h3>
            <span class="panel-meta">Last 15 minutes</span>
          </div>
          <svg id="chartSig" class="plot" role="img" aria-label="Model alpha in basis points with up and down toxicity probabilities"></svg>
          <div id="metaSigChart" class="legend"></div>
        </article>
      </div>
      <div class="detail-grid">
        <article class="panel surface"><h3>Feed &amp; simulator</h3><dl class="kv-list mono" id="kvEngine"></dl></article>
        <article class="panel surface"><h3>Signal &amp; guard status</h3><dl class="kv-list mono" id="kvSignals"></dl></article>
        <article class="panel surface"><h3>Historical benchmark</h3><dl class="kv-list mono" id="kvOos"></dl></article>
      </div>
    </section>
  </main>

  <script>
    const NS = "http://www.w3.org/2000/svg";
    const byId = id => document.getElementById(id);
    function write(id, value) {
      const element = byId(id);
      if (element.textContent !== value) element.textContent = value;
    }
    const colors = {
      accent: "var(--accent-primary)",
      positive: "var(--positive)",
      negative: "var(--negative)",
      neutral: "var(--text-secondary)",
    };
    function number(value, digits = 0) {
      const rounded = Math.abs(value) < .5 * 10 ** -digits ? 0 : value;
      return Number(rounded).toLocaleString("en-US", {
        minimumFractionDigits: digits, maximumFractionDigits: digits,
      });
    }
    const usd = (value, sign = false) => {
      const rounded = Math.abs(value) < .005 ? 0 : value;
      const prefix = rounded < 0 ? "-" : sign && rounded > 0 ? "+" : "";
      return prefix + "$" + number(Math.abs(rounded), 2);
    };
    const formatTime = (milliseconds, seconds = false) => new Date(milliseconds).toLocaleTimeString([], {
      hour12: false, hour: "2-digit", minute: "2-digit", ...(seconds && { second: "2-digit" }),
    });
    const bps = (value, digits = 2) => number(value, digits) + " bps";
    const percent = value => number(value * 100, 1) + "%";
    let autoRefresh = true;
    let minutes = 15;
    let snapshot = null;
    let polling = false;

    function svgEl(tag, attrs) {
      const el = document.createElementNS(NS, tag);
      for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, String(value));
      return el;
    }

    function renderChart(id, series, options) {
      const svg = byId(id);
      const width = svg.clientWidth;
      const height = svg.clientHeight;
      if (!width || !height) return;
      svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
      svg.replaceChildren();
      const add = (tag, attrs, label) => {
        const element = svgEl(tag, attrs);
        if (label !== undefined) element.textContent = label;
        svg.append(element);
      };
      const values = series.filter(line => !line.probability).flatMap(line => line.points.map(point => point.y));
      if (!values.length) {
        add("text", { x: width / 2, y: height / 2, class: "chart-empty", "text-anchor": "middle" }, options.empty);
        return;
      }
      if (options.zero) values.push(0);
      const left = options.left ?? 66;
      const right = width - (options.probability ? 38 : 12);
      const top = 16;
      const bottom = height - 25;
      const [start, end] = options.domain;
      const yMin = Math.min(...values);
      const yMax = Math.max(...values);
      const padding = (yMax - yMin) * .09 || (options.zero ? .1 : .01);
      const min = yMin - padding;
      const max = yMax + padding;
      const x = value => left + (value - start) / Math.max(1, end - start) * (right - left);
      const y = value => bottom - (value - min) / (max - min) * (bottom - top);
      const probabilityY = value => bottom - value * (bottom - top);
      const divisions = height < 160 ? 3 : 4;
      for (let i = 0; i <= divisions; i++) {
        const fraction = i / divisions;
        const yy = bottom - fraction * (bottom - top);
        add("line", { x1: left, y1: yy, x2: right, y2: yy, class: "chart-gridline" });
        add("text", { x: left - 8, y: yy + 4, class: "chart-axis", "text-anchor": "end" },
          options.formatY(min + (max - min) * fraction));
        if (options.probability) {
          add("text", { x: right + 6, y: yy + 4, class: "chart-axis" }, number(fraction * 100) + "%");
        }
      }
      if (options.zero) {
        add("line", { x1: left, y1: y(0), x2: right, y2: y(0), class: "chart-baseline" });
      }
      if (options.formatX) {
        const ticks = start === end ? 0 : width > 380 ? 4 : width > 230 ? 2 : 1;
        for (let i = 0; i <= ticks; i++) {
          const xx = left + (right - left) * i / (ticks || 1);
          add("text", {
            x: xx,
            y: height - 5,
            class: "chart-axis",
            "text-anchor": i === 0 ? "start" : i === ticks ? "end" : "middle",
          }, options.formatX(start + (end - start) * i / (ticks || 1)));
        }
      }

      for (const line of series) {
        const scaleY = line.probability ? probabilityY : y;
        const points = line.points.map(point => ({ ...point, time: point.x, x: x(point.x), y: scaleY(point.y) }));
        if (!points.length) continue;
        if (line.markers) {
          for (const point of points) {
            if (point.buy) {
              add("path", {
                d: `M${point.x},${point.y - 4} l4,4 -4,4 -4,-4 Z`,
                fill: colors.positive, stroke: "var(--bg-surface)",
              });
            } else {
              add("circle", { cx: point.x, cy: point.y, r: 4, fill: colors.negative, stroke: "var(--bg-surface)" });
            }
          }
          continue;
        }
        const segments = [[]];
        for (const point of points) {
          const previous = segments.at(-1).at(-1);
          if (previous && options.maxGap && point.time - previous.time > options.maxGap) segments.push([]);
          segments.at(-1).push(point);
        }
        const paths = segments.map(segment => segment.map((point, index) =>
          `${index ? "L" : "M"}${point.x.toFixed(1)},${point.y.toFixed(1)}`).join(" "));
        if (line.area) {
          const base = options.zero ? y(0) : bottom;
          const areas = segments.map((segment, index) =>
            `${paths[index]} L${segment.at(-1).x},${base} L${segment[0].x},${base} Z`);
          add("path", { d: areas.join(" "), fill: line.color, "fill-opacity": .10 });
        }
        add("path", {
          d: paths.join(" "), fill: "none", stroke: line.color, "stroke-width": line.width ?? 1.65,
          "stroke-linecap": "round", "stroke-linejoin": "round",
        });
        for (const segment of segments) {
          if (segment.length === 1) {
            add("circle", { cx: segment[0].x, cy: segment[0].y, r: 3, fill: line.color });
          }
        }
      }
    }

    function renderCharts() {
      if (!snapshot) return;
      const d = snapshot;
      const fills = d.fills_series;
      const telemetry = d.telemetry_series;
      const end = telemetry.at(-1)?.wall_ms ?? 0;
      const marketStart = end - minutes * 60_000;
      const visible = telemetry.filter(point => point.wall_ms >= marketStart);
      const fillMarkers = fills.filter(fill => fill.ts_ms >= marketStart && fill.ts_ms <= end);
      const numberOfSamples = number(visible.length);
      write("metaPriceChart", visible.length ? `${numberOfSamples} samples · Local time` : "");
      renderChart("chartPrice", [
        { points: visible.map(point => ({ x: point.wall_ms, y: point.target_mid })), color: colors.accent, area: true, width: 2 },
        { points: fillMarkers.map(fill => ({ x: fill.ts_ms, y: fill.price_usd, buy: fill.side === "Buy" })), markers: true },
      ], {
        domain: [marketStart, end], maxGap: 60_000, formatY: value => usd(value), formatX: formatTime,
        empty: "Waiting for market samples",
      });

      const firstFill = Math.max(1, d.all_sessions.total_fills - fills.length + 1);
      const fillDomain = [firstFill, firstFill + Math.max(0, fills.length - 1)];
      const pnl = fills.map((fill, i) => ({ x: firstFill + i, y: fill.cumulative_pnl_usd }));
      write("metaPnlChart", fills.length ? `Last ${number(fills.length)} recorded fills` : "");
      renderChart("chartPnl", [
        { points: pnl, color: (pnl.at(-1)?.y ?? 0) < 0 ? colors.negative : colors.positive, area: true },
      ], {
        domain: fillDomain, zero: true, formatY: value => usd(value),
        formatX: value => `#${number(value)}`, empty: "Waiting for simulated fills",
      });

      renderChart("chartPos", [
        { points: fills.map((fill, i) => ({ x: firstFill + i, y: fill.position_after })), color: colors.neutral, area: true },
      ], {
        domain: fillDomain, zero: true, formatY: value => number(value, 2),
        formatX: value => `#${number(value)}`, empty: "Waiting for simulated fills",
      });

      const signalStart = end - 15 * 60_000;
      const signalWindow = telemetry.filter(point => point.wall_ms >= signalStart);
      const timed = key => signalWindow.map(point => ({ x: point.wall_ms, y: point[key] }));
      renderChart("chartSig", [
        { points: timed("tox_down_prob"), color: colors.negative, probability: true, width: 1.15 },
        { points: timed("tox_up_prob"), color: colors.positive, probability: true, width: 1.15 },
        { points: timed("alpha_bps"), color: colors.accent },
      ], {
        domain: [signalStart, end], maxGap: 60_000, left: 64, zero: true, probability: true,
        formatY: value => bps(value, 1), formatX: formatTime, empty: "Waiting for model samples",
      });
    }

    function setKvList(id, rows) {
      const children = rows.map(([label, value, tone]) => {
        const row = document.createElement("div");
        const term = document.createElement("dt");
        const detail = document.createElement("dd");
        term.className = "kv-k";
        detail.className = tone ? `kv-v ${tone}` : "kv-v";
        term.textContent = label;
        detail.textContent = value;
        row.append(term, detail);
        return row;
      });
      byId(id).replaceChildren(...children);
    }

    function setSignalLegend(sig, available) {
      const entries = [
        [`Alpha ${available ? bps(sig.alpha_bps) : "—"}`, "info"],
        [`Down toxicity ${available ? percent(sig.tox_down_prob) : "—"}`, "neg"],
        [`Up toxicity ${available ? percent(sig.tox_up_prob) : "—"}`, "pos"],
      ];
      byId("metaSigChart").replaceChildren(...entries.map(([text, tone]) => {
        const item = document.createElement("span");
        const key = document.createElement("i");
        key.className = `legend-key ${tone}`;
        key.setAttribute("aria-hidden", "true");
        item.append(key, text);
        return item;
      }));
    }

    function renderFills(fills, total) {
      const root = byId("fillsBody");
      if (fills.length === 0) {
        write("fillsSummary", "No fills recorded");
        const row = document.createElement("tr");
        const cell = row.insertCell();
        cell.colSpan = 10;
        cell.className = "empty-msg";
        cell.textContent = "Simulated fills will appear here when the strategy trades.";
        root.replaceChildren(row);
        return;
      }
      write("fillsSummary", `Latest ${number(fills.length)} of ${number(total)}`);
      const rows = fills.map(fill => {
        const row = document.createElement("tr");
        row.className = "mono";
        const columns = [
          formatTime(fill.ts_ms, true), `S${fill.session}`, fill.side, number(fill.price_usd, 2),
          number(fill.qty, 3), usd(fill.notional_usd),
          fill.during_cancel_race ? "Maker (cancel race)" : (fill.is_maker ? "Maker" : "Taker"),
          number(fill.position_after, 3), usd(fill.session_pnl_usd, true),
          usd(fill.cumulative_pnl_usd, true),
        ];
        columns.forEach((text, index) => {
          const cell = row.insertCell();
          cell.textContent = text;
          if (index === 2) cell.className = `badge ${fill.side === "Buy" ? "buy" : "sell"}`;
          if (index === 6 && fill.during_cancel_race) cell.className = "warn";
          if (index === 8) cell.className = toneFor(fill.session_pnl_usd);
          if (index === 9) cell.className = toneFor(fill.cumulative_pnl_usd);
        });
        return row;
      });
      root.replaceChildren(...rows);
    }

    const healthLabels = {
      live: "Live feed", lagging: "Feed delayed", stale: "Feed stale",
      offline: "Engine offline", error: "Disconnected", paused: "Updates paused",
    };
    const healthMessages = {
      lagging: "The simulator is behind. Figures reflect the last received snapshot.",
      stale: "The simulator has stopped sending recent updates. Figures reflect the last received snapshot.",
      offline: "No simulator snapshot is available. Recorded history remains visible.",
      error: "Could not reach the dashboard data endpoint. Use Refresh now to retry.",
      paused: "Showing a snapshot. Use Refresh now to request a new one.",
    };

    function showHealth(state, age, haltReason = "") {
      byId("healthPill").className = `pill ${state}`;
      write("healthText", healthLabels[state]);
      write("feedAge", Number.isFinite(age) ? `${number(age, 1)}s ago` : "");
      const notice = haltReason ? `Simulator halted (${haltReason}).` : healthMessages[state] ?? "";
      const element = byId("statusNotice");
      if (element.textContent !== notice) element.textContent = notice;
      element.hidden = !notice;
    }

    function toneFor(value) {
      if (value <= -.005) return "neg";
      if (value >= .005) return "pos";
      return "";
    }

    function updateDashboard(d) {
      const p = d.paper;
      const sig = d.signals;
      const all = d.all_sessions;
      const available = d.health !== "offline";
      const value = formatted => available ? formatted : "—";

      write("titlePair", d.target_symbol);
      const spot = d.spot_symbol ? ` · Spot reference ${d.spot_symbol}` : "";
      write("subLine", `Market reference ${d.leader_symbol}${spot}`);
      const haltReason = p.halted ? p.halt_reason || "no reason reported" : "";
      showHealth(autoRefresh || d.health !== "live" ? d.health : "paused",
        autoRefresh ? d.status_age_sec : null, haltReason);

      write("kpiMid", p.target_mid > 0 ? usd(p.target_mid) : "—");
      const spread = `Spread ${bps(p.spread_bps)}`;
      const reference = p.leader_mid > 0 ? ` · Reference mid ${usd(p.leader_mid)}` : "";
      write("kpiAlpha", p.target_mid > 0 ? spread + reference : "Waiting for market quotes");
      const cumulative = available || all.total_fills ? usd(p.cumulative_net_pnl_usd, true) : "—";
      write("kpiCumPnl", cumulative);
      byId("kpiCumPnl").className = `figure mono ${toneFor(p.cumulative_net_pnl_usd)}`;
      write("kpiSessPnl", value(usd(p.session_net_pnl_usd, true)));
      byId("kpiSessPnl").className = `mono ${toneFor(p.session_net_pnl_usd)}`;
      write("kpiEquity", value(usd(p.equity_usd)));
      write("kpiMaxDd", value(usd(p.max_drawdown_usd)));

      const position = `${number(p.position_qty, 3)} ${d.target_symbol.replace(/USDC$/, "")}`;
      write("kpiPos", value(position));
      write("kpiOrders", available ? `${number(p.open_orders)} open orders · ${usd(p.position_notional_usd)} notional` : "");
      write("kpiFills", number(all.total_fills));
      write("kpiVolume", `${number(all.maker_fills)} maker · ${number(all.cancel_race_fills)} cancel race · ${usd(all.total_volume_usd)} volume`);
      write("kpiEvents", value(number(d.events_processed)));
      write("kpiProc", available ? `${number(d.events_per_sec)}/s · ${number(d.proc_p99_us, 1)} µs processing p99` : "");
      write("metaPosChart", available ? `Current ${position}` : "");
      setSignalLegend(sig, available);

      setKvList("kvEngine", [
        ["Simulator", value(p.halted ? "Halted" : "Running"), p.halted ? "neg" : ""],
        ["Execution engine", value(d.paper_engine === "rust_hft_cli" ? "Rust simulator" : d.paper_engine)],
        ["Session uptime", value(`${number(Math.floor(d.uptime_sec / 60))} min`)],
        ["Simulated fills this session", value(number(p.fills_total))],
        ["Bid / ask", p.target_mid > 0 ? `${number(p.target_bid, 2)} / ${number(p.target_ask, 2)}` : "—"],
        ["Spot events / reconnects", value(`${number(d.spot_events_processed)} / ${number(d.reconnects)}`)],
        ["Feed delay p50 (incl. clock skew)", value(`${number(d.feed_delay_p50_ms)} ms`)],
        ["Processing p50", value(`${number(d.proc_p50_us, 1)} µs`)],
        ["Modeled round trip", value(`${number(d.simulated_rtt_ms)} ms`)],
      ]);
      setKvList("kvSignals", [
        ["V4 model", value(d.model_loaded ? "Loaded" : "Unavailable")],
        ["Hawkes imbalance", value(number(sig.hawkes_imb, 3))],
        ["Toxicity guard", value(sig.toxic_pull ? "Triggered" : "Clear"), available && sig.toxic_pull ? "warn" : ""],
        ["Guard triggers / quotes", value(`${number(sig.toxic_shield_triggers)} / ${number(sig.shadow_quotes_evaluated)}`)],
        ["Post-only / risk rejects", value(`${number(p.post_only_rejects)} / ${number(p.risk_rejects)}`)],
        ["Cancels sent", value(number(p.cancels_sent))],
      ]);

      const oos = d.oos_benchmark;
      setKvList("kvOos", oos ? [
        ["72h out-of-sample P&L (0/4 bps)", usd(oos.net_pnl_usd, true), toneFor(oos.net_pnl_usd)],
        ["Sharpe (1m, annualized)", number(oos.sharpe_ann_1min, 2)],
        ["Max drawdown", usd(oos.max_drawdown_usd)],
        ["2s net markout", bps(oos.mean_net_markout_2s_bps, 3)],
        ["72h fills", number(oos.fills_total)],
        ["VIP0 P&L (2/5.5 bps)", oos.vip0_net_pnl_usd === null ? "—" : usd(oos.vip0_net_pnl_usd, true)],
      ] : [["Benchmark", "Unavailable"]]);

      if (!snapshot || all.total_fills !== snapshot.all_sessions.total_fills
          || d.recent_fills[0]?.ts_ms !== snapshot.recent_fills[0]?.ts_ms) {
        renderFills(d.recent_fills, all.total_fills);
      }
    }

    async function fetchStatus() {
      if (polling) return;
      polling = true;
      try {
        const res = await fetch("/api/dashboard", { cache: "no-store", signal: AbortSignal.timeout(6000) });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        updateDashboard(data);
        snapshot = data;
        renderCharts();
      } catch {
        showHealth("error");
      } finally {
        polling = false;
      }
    }

    byId("refreshNow").addEventListener("click", fetchStatus);
    byId("toggleAuto").addEventListener("click", event => {
      autoRefresh = !autoRefresh;
      event.currentTarget.setAttribute("aria-pressed", String(autoRefresh));
      event.currentTarget.textContent = autoRefresh ? "Auto refresh (2s)" : "Auto refresh paused";
      if (autoRefresh) {
        fetchStatus();
      } else if (snapshot && byId("healthPill").classList.contains("live")) {
        const paper = snapshot.paper;
        showHealth("paused", null, paper.halted ? paper.halt_reason || "no reason reported" : "");
      }
    });
    byId("marketRange").addEventListener("click", event => {
      const choice = event.target.closest("button");
      if (!choice) return;
      minutes = Number(choice.dataset.minutes);
      for (const button of event.currentTarget.querySelectorAll("button")) {
        button.setAttribute("aria-pressed", String(button === choice));
      }
      renderCharts();
    });

    const plots = new ResizeObserver(() => renderCharts());
    document.querySelectorAll(".plot").forEach(plot => plots.observe(plot));
    fetchStatus();
    setInterval(() => { if (autoRefresh) fetchStatus(); }, 2000);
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
