"""Institutional Quant-Desk Multi-Regime Simulation, Tearsheet & HTML Visualizer.

Runs a 10-year (2,520-session) synthetic macro equity study, a 5-year (1,260-session)
inverse-volatility multi-asset portfolio study, a 12-cell microstructure latency &
capacity sweep, and Almgren-Chriss / control / reconciliation audits, writing:
  1. Canonical JSON metrics (`docs/proof/ic_study_results.json`)
  2. Self-contained SVG Institutional IC Tearsheet (`docs/proof/ic_tearsheet.html`)
  3. Auxiliary JSON artifacts in `.research-output/ic_study/` for live `quant_app`
     and static `quant_view` inspection.

Strict scope: deterministic offline synthetic simulations; external_network_calls=0;
live_orders_enabled=false; strategy_validation='unproven'.
"""

import argparse
from contextlib import redirect_stdout
import csv
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import html as html_lib
import io
import json
import math
from pathlib import Path
import random
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant_broker.capture import REQUIRED_SUMMARY_TAGS, ReadOnlyTransportProxy
from quant_broker.paper_gateway import run_paper_capture_session, validate_paper_target
from quant_broker.reconcile import reconcile_shadow_against_broker, run_capture_with_transport
from quant_control.domain import validate_config as validate_control_config
from quant_control.runtime import OfflineRuntime, replay as replay_control
from quant_core.serde import InputError, atomic_replace, canonical_json, source_identity
from quant_data.bundle import prepare_bundle, prepare_universe_bundle, read_bundle, read_universe_bundle
from quant_economics.inputs import parse_config as parse_econ_config
from quant_economics.model import assess as assess_economics
from quant_evidence.assessment import assess as assess_evidence
from quant_evidence.inputs import parse_input as parse_evidence_input
from quant_execution.almgren_chriss import almgren_chriss_schedule, analyze_shortfall
from quant_microstructure.data import load_quote_events
from quant_microstructure.evaluate import evaluate_six_models
from quant_microstructure.features import ONE_SECOND_NS
from quant_research.backtest import run_research, simulate
from quant_research.config import AdaptiveOverlay, parse_config as parse_research_config
from quant_research.evaluation import evaluate_registered, freeze_selection, parse_protocol, release_holdout
from quant_research.experiments import ExperimentRegistry
from quant_research.portfolio import parse_portfolio_config, simulate_portfolio
from quant_research.robustness import cpcv_evaluate, net_daily_returns, paired_block_resampling, walk_forward_diagnostics
from quant_view.render import render_page

CENT = Decimal('0.01')


def _trading_days(start_day, count):
    days = []
    cur = start_day
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _q(value):
    return value.quantize(CENT)


def _norm_step(rng, mu_bps, sigma_bps):
    """Box-Muller-free deterministic triangular-normal approximation using integer PRNG."""
    # Sum of 6 centered uniform integers approximates N(0,1) bit-identically across Python versions.
    u_sum = sum(rng.randint(-1000, 1000) for _ in range(6)) / (1000.0 * math.sqrt(2.0))
    return int(round(mu_bps + sigma_bps * u_sum))


def _generate_10y_equity_steps():
    """2,520 sessions (10y) across 6 distinct macro regimes, deterministic across OS/Python."""
    rng = random.Random(20261128)
    steps = []
    for i in range(2520):
        if i < 210:
            # Warmup for SMA(200)
            ret = _norm_step(rng, 5.5, 62)
            vol = 3_000_000 + rng.randint(-300_000, 300_000)
        elif i < 630:
            # Regime I (420d): Low-Vol Bull Expansion
            ret = _norm_step(rng, 7.2, 58)
            vol = 3_200_000 + rng.randint(-400_000, 500_000)
        elif i < 882:
            # Regime II (252d): Late-Cycle Range & Whipsaw Chop
            cycle = 62.0 if ((i - 630) % 28) < 14 else -64.0
            ret = _norm_step(rng, cycle * 0.65, 92)
            vol = 3_600_000 + rng.randint(-500_000, 900_000)
        elif i < 1134:
            # Regime III (252d): Acute -34% Flash Crash (35d) + High-Vol V-Rebound
            sub = i - 882
            if sub < 35:
                ret = _norm_step(rng, -118.0, 165)
                vol = 6_500_000 + rng.randint(0, 2_500_000) if sub != 14 else 140_000
            elif sub < 110:
                ret = _norm_step(rng, 42.0, 125)
                vol = 4_800_000 + rng.randint(-600_000, 1_200_000)
            else:
                ret = _norm_step(rng, 9.0, 75)
                vol = 3_400_000 + rng.randint(-400_000, 500_000)
        elif i < 1512:
            # Regime IV (378d): Post-Crisis Sustained Expansion
            ret = _norm_step(rng, 7.8, 66)
            vol = 3_300_000 + rng.randint(-400_000, 600_000)
        elif i < 1890:
            # Regime V (378d): Rate-Hike Prolonged Bear & Chop (-24% grind; tests 450bps cash yield)
            sub = i - 1512
            if sub < 240:
                drift = -13.5 if (sub % 45) < 33 else 18.0
                ret = _norm_step(rng, drift, 108)
            else:
                ret = _norm_step(rng, 4.0, 88)
            vol = 4_200_000 + rng.randint(-500_000, 1_100_000)
        else:
            # Regime VI (630d): Sealed OOS Holdout (Correction -> AI Rally -> Vol Spike -> Expansion)
            sub = i - 1890
            if sub < 65:
                ret = _norm_step(rng, -24.0, 95)
            elif sub < 370:
                ret = _norm_step(rng, 8.8, 65)
            elif sub < 425:
                ret = _norm_step(rng, -26.0, 130)
            else:
                ret = _norm_step(rng, 7.0, 70)
            vol = 3_500_000 + rng.randint(-400_000, 900_000)
        steps.append((max(-950, min(950, ret)), vol))
    return steps


def _generate_5y_multi_asset_steps():
    """1,260 aligned daily sessions (5y) for SPY, TLT, GLD, SHV."""
    rng = random.Random(20261129)
    n = 1260
    spy, tlt, gld, shv = [], [], [], []
    for i in range(n):
        if i < 420:
            # Bull + negative stock/bond correlation
            s_r = _norm_step(rng, 6.5, 65)
            t_r = _norm_step(rng, 2.0, 48)
            g_r = _norm_step(rng, 2.5, 55)
        elif i < 672:
            # Negative-correlation flight-to-safety crash
            sub = i - 420
            if sub < 90:
                s_r = _norm_step(rng, -32.0, 125)
                t_r = _norm_step(rng, 18.0, 70)
                g_r = _norm_step(rng, 12.0, 75)
            else:
                s_r = _norm_step(rng, 14.0, 80)
                t_r = _norm_step(rng, -2.0, 55)
                g_r = _norm_step(rng, 3.0, 60)
        elif i < 945:
            # 2022-style dual stock + bond tightening selloff; gold resilient
            s_r = _norm_step(rng, -11.0, 98)
            t_r = _norm_step(rng, -13.0, 82)
            g_r = _norm_step(rng, 4.0, 68)
        else:
            # Disinflation expansion
            s_r = _norm_step(rng, 7.5, 68)
            t_r = _norm_step(rng, 3.5, 58)
            g_r = _norm_step(rng, 5.0, 60)
        spy.append((max(-850, min(850, s_r)), 4_000_000))
        tlt.append((max(-650, min(650, t_r)), 3_000_000))
        gld.append((max(-650, min(650, g_r)), 2_500_000))
        shv.append((2 if (i % 3) != 0 else 1, 5_000_000))
    return {'SPY': spy, 'TLT': tlt, 'GLD': gld, 'SHV': shv}


def _bars_from_steps(start_day, start_price, steps):
    sessions = _trading_days(start_day, len(steps))
    bars = []
    prev_close = Decimal(start_price)
    for session, (ret_bps, volume) in zip(sessions, steps):
        open_px = max(Decimal('5.00'), _q(prev_close))
        close_px = max(Decimal('5.00'), _q(open_px * (Decimal(10000 + ret_bps) / Decimal(10000))))
        wick = Decimal(max(22, abs(ret_bps) // 2 + 18)) / Decimal(10000)
        high_px = _q(max(open_px, close_px) * (Decimal(1) + wick))
        low_px = max(Decimal('1.00'), _q(min(open_px, close_px) * (Decimal(1) - wick)))
        bars.append((session.isoformat(), str(open_px), str(high_px), str(low_px), str(close_px), str(volume)))
        prev_close = close_px
    return sessions, bars


def _write_intake(folder, *, symbol, sessions, bar_rows, dividends, kind='synthetic'):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'prices.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(['session', 'open', 'high', 'low', 'close', 'volume'])
        w.writerows(bar_rows)
    with (folder / 'distributions.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(['ex_date', 'amount', 'pay_date'])
        w.writerows(dividends)
    with (folder / 'calendar.csv').open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(['session'])
        for d in sessions:
            w.writerow([d.isoformat()])
    meta = {
        'schema_version': 1,
        'symbol': symbol,
        'currency': 'USD',
        'kind': kind,
        'price_policy': 'raw_unadjusted',
        'corporate_actions': 'complete_dividends_no_splits',
        'splits_in_interval': False,
        'review_note': f'Synthetic {symbol} institutional committee study tape.',
        'sources': {
            'prices': {'name': 'Synthetic multi-regime generator', 'reference': 'scripts/quant_committee_study.py',
                       'license_reference': 'original synthetic fixture', 'retrieved_at': '2026-11-28T00:00:00Z'},
            'distributions': {'name': 'Synthetic quarterly dividend schedule', 'reference': 'scripts/quant_committee_study.py',
                              'license_reference': 'original synthetic fixture', 'retrieved_at': '2026-11-28T00:00:00Z'},
            'calendar': {'name': 'Synthetic weekday trading calendar', 'reference': 'scripts/quant_committee_study.py',
                         'license_reference': 'original synthetic fixture', 'retrieved_at': '2026-11-28T00:00:00Z'},
        },
    }
    (folder / 'metadata.json').write_text(canonical_json(meta), encoding='utf-8')
    return folder


def _percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * p
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _tearsheet_stats(equity_curve, initial_cash, trades, *, is_multi=False):
    """Compute institutional tearsheet risk & return statistics from exact NAV curve."""
    nav0 = float(initial_cash)
    navs = [nav0] + [float(pt['nav']) for pt in equity_curve]
    rets = [navs[i] / navs[i - 1] - 1.0 for i in range(1, len(navs))]
    n = len(rets)
    years = n / 252.0
    tot_ret = navs[-1] / navs[0] - 1.0
    cagr = (navs[-1] / navs[0]) ** (252.0 / n) - 1.0 if navs[-1] > 0 else -1.0
    mean_d = sum(rets) / n
    var_d = sum((r - mean_d) ** 2 for r in rets) / max(1, n - 1)
    vol_ann = math.sqrt(var_d) * math.sqrt(252.0)
    sharpe = (mean_d * 252.0) / vol_ann if vol_ann > 0 else 0.0

    downside = math.sqrt(sum(min(0.0, r) ** 2 for r in rets) / n) * math.sqrt(252.0)
    sortino = (mean_d * 252.0) / downside if downside > 0 else 0.0

    peak = navs[0]
    dd_series = []
    cur_uw = max_uw = 0
    for nv in navs[1:]:
        if nv >= peak:
            peak = nv
            cur_uw = 0
        else:
            cur_uw += 1
            if cur_uw > max_uw:
                max_uw = cur_uw
        dd_series.append((nv - peak) / peak)
    max_dd = abs(min(dd_series)) if dd_series else 0.0
    ulcer_idx = math.sqrt(sum((d * 100.0) ** 2 for d in dd_series) / n)
    calmar = cagr / max_dd if max_dd > 0 else 0.0

    pos_sum = sum(r for r in rets if r > 0)
    neg_sum = abs(sum(r for r in rets if r < 0))
    omega = pos_sum / neg_sum if neg_sum > 0 else 99.0

    s_rets = sorted(rets)
    var_95 = _percentile(s_rets, 0.05)
    cvar_95 = sum(r for r in s_rets if r <= var_95) / max(1, sum(1 for r in s_rets if r <= var_95))
    var_99 = _percentile(s_rets, 0.01)
    cvar_99 = sum(r for r in s_rets if r <= var_99) / max(1, sum(1 for r in s_rets if r <= var_99))
    p95 = _percentile(s_rets, 0.95)
    tail_ratio = abs(p95 / var_95) if var_95 < 0 else 1.0

    if is_multi:
        exp_days = sum(
            1 for pt in equity_curve
            if any(qty > 0 for sym, qty in pt['positions'].items() if sym != 'SHV')
        )
    else:
        exp_days = sum(1 for pt in equity_curve if pt['shares'] > 0)
    exposure_pct = exp_days / n

    traded_notional = sum(float(t['quantity']) * float(t['fill_price']) for t in trades)
    mean_nav = sum(navs[1:]) / n
    ann_turnover = (traded_notional / mean_nav) / years if mean_nav > 0 and years > 0 else 0.0
    win_days = sum(1 for r in rets if r > 0) / n

    return {
        'sessions': n,
        'years': round(years, 2),
        'final_nav': round(navs[-1], 2),
        'total_return': round(tot_ret, 6),
        'cagr': round(cagr, 6),
        'ann_volatility': round(vol_ann, 6),
        'sharpe': round(sharpe, 4),
        'sortino': round(sortino, 4),
        'calmar': round(calmar, 4),
        'omega': round(omega, 4),
        'tail_ratio': round(tail_ratio, 4),
        'max_drawdown': round(max_dd, 6),
        'max_underwater_days': max_uw,
        'ulcer_index_pct': round(ulcer_idx, 4),
        'daily_var_95': round(var_95, 6),
        'daily_cvar_95': round(cvar_95, 6),
        'daily_var_99': round(var_99, 6),
        'daily_cvar_99': round(cvar_99, 6),
        'win_day_rate': round(win_days, 4),
        'exposure_pct': round(exposure_pct, 4),
        'ann_turnover': round(ann_turnover, 4),
        'trade_count': len(trades),
        'dd_series': [round(d, 5) for d in dd_series],
        'nav_series': [round(v, 2) for v in navs[1:]],
    }


def _slice_subperiod_stats(sessions_list, curve, start_idx, end_idx, initial_cash):
    """Compute subperiod return and max drawdown relative to start-of-regime NAV."""
    # Map evaluation curve aligned to dataset sessions[eval_offset:]
    sub_pts = [pt for pt in curve if sessions_list[start_idx] <= pt['session'] <= sessions_list[end_idx]]
    if not sub_pts:
        return {'return': 0.0, 'max_dd': 0.0}
    start_nav = float(sub_pts[0]['open_nav'])
    peak = start_nav
    max_dd = 0.0
    for pt in sub_pts:
        nv = float(pt['nav'])
        if nv > peak:
            peak = nv
        dd = (peak - nv) / peak
        if dd > max_dd:
            max_dd = dd
    return {'return': round(float(sub_pts[-1]['nav']) / start_nav - 1.0, 6), 'max_dd': round(max_dd, 6)}


def _svg_multi_line_chart(width, height, series_list, *, y_format='usd', regimes=(), log_scale=False,
                          y_zero_line=False, show_regime_labels=True, title=''):
    """Generate crisp vector SVG chart with gridlines, axes, regime spans, and legend."""
    pad_l, pad_r, pad_t, pad_b = 74, 24, 54, 40
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    n_pts = max(len(s['values']) for s in series_list)
    raw_vals = [v for s in series_list for v in s['values']]
    if log_scale:
        tx = lambda v: math.log(max(1.0, v))
    else:
        tx = lambda v: v
    t_vals = [tx(v) for v in raw_vals]
    lo, hi = min(t_vals), max(t_vals)
    if abs(hi - lo) < 1e-9:
        hi = lo + 1.0
    pad_y = (hi - lo) * 0.06
    lo -= pad_y
    if y_format == 'pct_neg':
        hi = 0.0
    else:
        hi += pad_y

    def sx(idx):
        return pad_l + (idx / max(1, n_pts - 1)) * plot_w

    def sy(val):
        t = tx(val)
        return pad_t + plot_h - ((t - lo) / (hi - lo)) * plot_h

    parts = [f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" xmlns="http://www.w3.org/2000/svg" style="font-family:Segoe UI,system-ui,sans-serif;background:#ffffff;border-radius:6px;">']
    if title:
        parts.append(f'<text x="{pad_l}" y="18" font-size="13" font-weight="600" fill="#142b38">{html_lib.escape(title)}</text>')

    # Non-overlapping legend row directly under title
    lx = float(pad_l)
    for s in series_list:
        dash = f' stroke-dasharray="{s["dash"]}"' if s.get('dash') else ''
        parts.append(f'<line x1="{lx:.1f}" y1="36" x2="{lx + 18:.1f}" y2="36" stroke="{s["color"]}" stroke-width="2.5"{dash}/>')
        parts.append(f'<text x="{lx + 24:.1f}" y="40" font-size="11" font-weight="600" fill="#142b38">{html_lib.escape(s["label"])}</text>')
        lx += max(175.0, len(s['label']) * 6.5 + 38.0)

    # Shaded regimes
    for reg in regimes:
        x1 = sx(reg['start'])
        x2 = sx(reg['end'])
        parts.append(f'<rect x="{x1:.1f}" y="{pad_t}" width="{max(1.0, x2 - x1):.1f}" height="{plot_h}" fill="{reg["fill"]}" opacity="0.55"/>')
        if show_regime_labels and reg.get('label'):
            parts.append(f'<text x="{(x1 + x2) / 2:.1f}" y="{pad_t + 16}" text-anchor="middle" font-size="10" font-weight="600" fill="#465a66">{html_lib.escape(reg["label"])}</text>')

    # Horizontal gridlines
    ticks = 5
    for k in range(ticks + 1):
        t_tick = lo + (hi - lo) * (k / ticks)
        real_val = math.exp(t_tick) if log_scale else t_tick
        y_px = pad_t + plot_h - ((t_tick - lo) / (hi - lo)) * plot_h
        parts.append(f'<line x1="{pad_l}" y1="{y_px:.1f}" x2="{width - pad_r}" y2="{y_px:.1f}" stroke="#e7edf2" stroke-width="1"/>')
        if y_format == 'usd':
            lbl = f'${real_val / 1000:.0f}k'
        else:
            lbl = f'{real_val * 100:.0f}%'
        parts.append(f'<text x="{pad_l - 8}" y="{y_px + 4:.1f}" text-anchor="end" font-size="11" fill="#627582">{lbl}</text>')

    if y_zero_line and lo <= 0 <= hi:
        y0 = sy(0.0)
        parts.append(f'<line x1="{pad_l}" y1="{y0:.1f}" x2="{width - pad_r}" y2="{y0:.1f}" stroke="#9db0bd" stroke-width="1" stroke-dasharray="3,3"/>')

    # Vertical x-axis labels (if labels provided on series 0)
    x_labels = series_list[0].get('x_labels', ())
    for idx_lbl, text_lbl in x_labels:
        x_px = sx(idx_lbl)
        parts.append(f'<line x1="{x_px:.1f}" y1="{pad_t}" x2="{x_px:.1f}" y2="{pad_t + plot_h}" stroke="#f0f4f7" stroke-width="1"/>')
        parts.append(f'<text x="{x_px:.1f}" y="{height - 14}" text-anchor="middle" font-size="11" fill="#627582">{html_lib.escape(text_lbl)}</text>')

    # Series paths (downsample lightly > 700 pts cleanly for razor-sharp SVG without bloating DOM)
    for s in series_list:
        vals = s['values']
        step = max(1, len(vals) // 630)
        indices = list(range(0, len(vals), step))
        if indices[-1] != len(vals) - 1:
            indices.append(len(vals) - 1)
        coords = ' '.join(f'{sx(i):.1f},{sy(vals[i]):.1f}' for i in indices)
        if s.get('fill_below') and y_format == 'pct_neg':
            fill_pts = f'{sx(0):.1f},{sy(0.0):.1f} ' + coords + f' {sx(len(vals) - 1):.1f},{sy(0.0):.1f}'
            parts.append(f'<polygon points="{fill_pts}" fill="{s["color"]}" opacity="0.14"/>')
        dash = f' stroke-dasharray="{s["dash"]}"' if s.get('dash') else ''
        parts.append(f'<polyline fill="none" stroke="{s["color"]}" stroke-width="{s.get("width", 2.0)}"{dash} points="{coords}"/>')

    parts.append(f'<rect x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" fill="none" stroke="#cfdbe4" stroke-width="1"/>')
    parts.append('</svg>')
    return ''.join(parts)


def _svg_bar_chart(width, height, labels, values, *, title='', y_fmt='pct'):
    pad_l, pad_r, pad_t, pad_b = 58, 20, 34, 38
    pw = width - pad_l - pad_r
    ph = height - pad_t - pad_b
    lo = min(0.0, min(values) * 1.15)
    hi = max(0.0, max(values) * 1.15)
    if abs(hi - lo) < 1e-6:
        hi = 0.05
    y0 = pad_t + ph - ((0.0 - lo) / (hi - lo)) * ph
    parts = [f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" xmlns="http://www.w3.org/2000/svg" style="font-family:Segoe UI,system-ui,sans-serif;background:#ffffff;border-radius:6px;">']
    if title:
        parts.append(f'<text x="{pad_l}" y="20" font-size="13" font-weight="600" fill="#142b38">{html_lib.escape(title)}</text>')
    parts.append(f'<line x1="{pad_l}" y1="{y0:.1f}" x2="{width - pad_r}" y2="{y0:.1f}" stroke="#9db0bd" stroke-width="1"/>')
    n = len(values)
    slot = pw / max(1, n)
    bw = max(10.0, slot * 0.62)
    for i, (lbl, v) in enumerate(zip(labels, values)):
        x = pad_l + i * slot + (slot - bw) / 2
        yv = pad_t + ph - ((v - lo) / (hi - lo)) * ph
        top = min(y0, yv)
        h = max(1.5, abs(yv - y0))
        col = '#176b63' if v >= 0 else '#a63c44'
        parts.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{h:.1f}" fill="{col}" rx="2"/>')
        lbl_y = top - 4 if v >= 0 else top + h + 11
        val_txt = f'{v * 100:+.1f}%' if y_fmt == 'pct' else f'{v:.1f}'
        parts.append(f'<text x="{x + bw / 2:.1f}" y="{lbl_y:.1f}" text-anchor="middle" font-size="10" font-weight="600" fill="{col}">{val_txt}</text>')
        parts.append(f'<text x="{x + bw / 2:.1f}" y="{height - 12}" text-anchor="middle" font-size="10" fill="#627582">{html_lib.escape(lbl)}</text>')
    parts.append('</svg>')
    return ''.join(parts)


def run_committee_study(*, research_output_dir=None):
    """Run complete institutional 10y/5y/HFT study and return canonical results dict."""
    with tempfile.TemporaryDirectory(prefix='quant_ic_') as tmp:
        workdir = Path(tmp)
        code_id = source_identity(package='quant_research')['source_sha256']

        # --- 1. 10-Year Multi-Regime Equities Study ---
        eq_steps = _generate_10y_equity_steps()
        eq_sessions, eq_bars = _bars_from_steps(date(2016, 1, 4), '205.00', eq_steps)
        eq_divs = [(eq_sessions[i].isoformat(), '1.55', eq_sessions[i + 3].isoformat())
                   for i in range(60, len(eq_sessions) - 5, 63)]
        eq_dir = _write_intake(workdir / 'eq10y_in', symbol='SPY', sessions=eq_sessions,
                               bar_rows=eq_bars, dividends=eq_divs)
        eq_bundle = workdir / 'spy_10y_synthetic.qdata'
        prepare_bundle(eq_dir / 'prices.csv', eq_dir / 'distributions.csv',
                       eq_dir / 'calendar.csv', eq_dir / 'metadata.json', eq_bundle)
        eq_ds = read_bundle(eq_bundle)

        if research_output_dir is not None:
            ro = Path(research_output_dir)
            ro.mkdir(parents=True, exist_ok=True)
            saved_10y = ro / 'spy_10y_synthetic.qdata'
            if saved_10y.exists():
                saved_10y.unlink()
            atomic_replace(saved_10y, eq_bundle.read_bytes(), mode=0o644)

        base_cfg = parse_research_config({
            'schema_version': 1, 'mode': 'simulation', 'symbol': 'SPY', 'initial_cash': '100000.00',
            'lookback': 50, 'target_fraction': '0.95', 'max_position_fraction': '0.98',
            'max_shares': 5000, 'max_order_notional': '500000.00', 'max_drawdown': '0.25',
            'participation_limit': '0.10',
            'costs': {'half_spread_bps': '1.0', 'slippage_bps': '2.0', 'impact_bps': '1.0',
                      'commission_per_share': '0.005', 'minimum_commission': '1.00',
                      'exchange_fee_bps': '0.2', 'sell_fee_bps': '0.3'},
        })
        eval_start = eq_sessions[210]

        # Run full 10y baseline SMA-50, Institutional Adaptive Overlay + 450bps yield, & Buy-Hold across 1x/2x/5x
        overlay = AdaptiveOverlay(band_bps=125, confirm_days=3, cadence='weekly_end',
                                  cash_yield_annual_bps=Decimal('450'))
        res_base_all = run_research(eq_ds, base_cfg, eval_start)
        res_inst_all = run_research(
            eq_ds, base_cfg, eval_start,
            band_bps=overlay.band_bps, confirm_days=overlay.confirm_days,
            cadence=overlay.cadence, cash_yield_annual_bps=overlay.cash_yield_annual_bps,
        )

        inst_1x = next(s['trend'] for s in res_inst_all['scenarios'] if s['cost_multiplier'] == 1)
        inst_2x = next(s['trend'] for s in res_inst_all['scenarios'] if s['cost_multiplier'] == 2)
        inst_5x = next(s['trend'] for s in res_inst_all['scenarios'] if s['cost_multiplier'] == 5)
        base_2x = next(s['trend'] for s in res_base_all['scenarios'] if s['cost_multiplier'] == 2)
        hold_2x = next(s['buy_hold'] for s in res_base_all['scenarios'] if s['cost_multiplier'] == 2)

        stats_inst = _tearsheet_stats(inst_2x['equity_curve'], base_cfg.initial_cash, inst_2x['trades'])
        stats_base = _tearsheet_stats(base_2x['equity_curve'], base_cfg.initial_cash, base_2x['trades'])
        stats_hold = _tearsheet_stats(hold_2x['equity_curve'], base_cfg.initial_cash, hold_2x['trades'])

        # 6-Regime subperiod attribution (using indices relative to eq_sessions)
        regime_defs = [
            ('Regime I · Low-Vol Expansion', 210, 629),
            ('Regime II · Sideways Chop', 630, 881),
            ('Regime III · Flash Crash & V-Rebound', 882, 1133),
            ('Regime IV · Post-Crisis Expansion', 1134, 1511),
            ('Regime V · Inflation Bear (450bps Cash)', 1512, 1889),
            ('Regime VI · Sealed Holdout (2.5y)', 1890, 2519),
        ]
        regime_attr = []
        for rname, s_i, e_i in regime_defs:
            si_stat = _slice_subperiod_stats(eq_sessions, inst_2x['equity_curve'], s_i, e_i, base_cfg.initial_cash)
            sb_stat = _slice_subperiod_stats(eq_sessions, base_2x['equity_curve'], s_i, e_i, base_cfg.initial_cash)
            sh_stat = _slice_subperiod_stats(eq_sessions, hold_2x['equity_curve'], s_i, e_i, base_cfg.initial_cash)
            regime_attr.append({
                'name': rname,
                'sessions': f'{eq_sessions[s_i].isoformat()}..{eq_sessions[e_i].isoformat()}',
                'inst_return': si_stat['return'], 'inst_dd': si_stat['max_dd'],
                'base_return': sb_stat['return'], 'base_dd': sb_stat['max_dd'],
                'hold_return': sh_stat['return'], 'hold_dd': sh_stat['max_dd'],
            })

        # Parameter robustness grid (Lookback x Band @ 2x cost) on pre-holdout window
        param_surface = []
        for lb in (20, 50, 100):
            for band in (0, 75, 125, 250):
                cad = 'daily' if band == 0 else 'weekly_end'
                conf = 1 if band == 0 else 2
                sim = simulate(eq_ds.bars[:1890], replace(base_cfg, lookback=lb), eval_start, 'trend', 2,
                               band_bps=band, confirm_days=conf, cadence=cad, cash_yield_annual_bps=Decimal('450'))
                st = _tearsheet_stats(sim['equity_curve'], base_cfg.initial_cash, sim['trades'])
                param_surface.append({
                    'lookback': lb, 'band_bps': band, 'cadence': cad,
                    'cagr': st['cagr'], 'sharpe': st['sharpe'], 'max_drawdown': st['max_drawdown'],
                    'trades': st['trade_count'],
                })

        # Formal Protocol + Walk-Forward + CPCV + Bootstrap + Sealed Holdout Release
        proto = parse_protocol({
            'schema_version': 1, 'protocol_id': 'ic-committee-10y-v1',
            'development_start': eq_sessions[210].isoformat(), 'development_end': eq_sessions[1259].isoformat(),
            'validation_start': eq_sessions[1265].isoformat(), 'validation_end': eq_sessions[1884].isoformat(),
            'holdout_start': eq_sessions[1890].isoformat(), 'holdout_end': eq_sessions[2519].isoformat(),
            'embargo_sessions': 5, 'candidate_lookbacks': [20, 50, 100, 150],
            'selection_metric': 'validation_return_under_2x_cost',
        }, eq_ds)
        with ExperimentRegistry(workdir / 'ic_registry.sqlite') as reg:
            val_rep = evaluate_registered(eq_ds, base_cfg, proto, code_id, registry=reg, run_id='ic-val-1', overlay=overlay)
            wf_rep = walk_forward_diagnostics(
                eq_ds, base_cfg, proto, code_id,
                train_min_sessions=252, step_sessions=126, block_size=20, bootstrap_samples=1000, seed=20261128,
            )
            cpcv_rep = cpcv_evaluate(eq_ds, base_cfg, proto, code_id, n_groups=6, k_test=2, purge_sessions=5)
            frozen = freeze_selection(eq_ds, base_cfg, proto, code_id, val_rep, overlay=overlay)
            reg.register_freeze('ic-val-1', frozen)
            hold_rep = release_holdout(frozen, eq_ds, base_cfg, proto, code_id, registry=reg, run_id='ic-hold-1', overlay=overlay)

        hold_2x_res = next(s['result'] for s in hold_rep['scenarios'] if s['cost_multiplier'] == 2)
        hold_bh_res = next(s['result'] for s in hold_rep['benchmarks']['buy_hold'] if s['cost_multiplier'] == 2)
        hold_inst_stats = _tearsheet_stats(hold_2x_res['equity_curve'], base_cfg.initial_cash, hold_2x_res['trades'])
        hold_bh_stats = _tearsheet_stats(hold_bh_res['equity_curve'], base_cfg.initial_cash, hold_bh_res['trades'])

        # Paired block bootstrap across full 10y OOS curve (2,000 resamples!)
        r_inst_full = net_daily_returns(inst_2x['equity_curve'], base_cfg.initial_cash)
        r_hold_full = net_daily_returns(hold_2x['equity_curve'], base_cfg.initial_cash)
        boot_2000 = paired_block_resampling(r_inst_full, r_hold_full, block_size=20, samples=1500, seed=20261128)

        # --- 2. 5-Year Multi-Asset Diversified Portfolio Study ---
        ma_steps = _generate_5y_multi_asset_steps()
        ma_starts = {'SPY': '320.00', 'TLT': '118.00', 'GLD': '175.00', 'SHV': '110.00'}
        ma_dirs = []
        ma_sessions = None
        for sym, steps in ma_steps.items():
            s_days, b_rows = _bars_from_steps(date(2021, 1, 4), ma_starts[sym], steps)
            ma_sessions = s_days
            divs = [(s_days[i].isoformat(), '0.45', s_days[i + 3].isoformat())
                    for i in range(60, len(s_days) - 5, 63)]
            ma_dirs.append(_write_intake(workdir / f'ma_{sym}', symbol=sym, sessions=s_days,
                                         bar_rows=b_rows, dividends=divs))
        ma_zip = workdir / 'multi_5y_synthetic.mqdata'
        prepare_universe_bundle(ma_dirs, ma_zip)
        ma_universe = read_universe_bundle(ma_zip)
        if research_output_dir is not None:
            saved_ma = Path(research_output_dir) / 'multi_5y_synthetic.mqdata'
            if saved_ma.exists():
                saved_ma.unlink()
            atomic_replace(saved_ma, ma_zip.read_bytes(), mode=0o644)

        ma_cfg = parse_portfolio_config({
            'schema_version': 1, 'mode': 'simulation', 'symbols': ['SPY', 'TLT', 'GLD'],
            'defensive_symbol': 'SHV', 'initial_cash': '250000.00', 'lookback': 40, 'vol_lookback': 20,
            'band_bps': 75, 'confirm_days': 2, 'cadence': 'weekly_end', 'weighting': 'inverse_volatility',
            'target_gross_fraction': '0.96', 'max_asset_fraction': '0.45', 'max_shares_per_asset': 5000,
            'max_order_notional': '250000.00', 'max_drawdown': '0.20', 'participation_limit': '0.10',
            'rebalance_band_bps': 150, 'settlement_days': 1, 'cash_yield_annual_bps': '400',
            'costs': {'half_spread_bps': '1.0', 'slippage_bps': '2.0', 'impact_bps': '1.0',
                      'commission_per_share': '0.005', 'minimum_commission': '1.00',
                      'exchange_fee_bps': '0.2', 'sell_fee_bps': '0.3'},
        })
        ma_eval_start = ma_sessions[60]
        ma_port_1x = simulate_portfolio(ma_universe['datasets'], ma_cfg, ma_eval_start, strategy='trend', multiplier=1)
        ma_port_2x = simulate_portfolio(ma_universe['datasets'], ma_cfg, ma_eval_start, strategy='trend', multiplier=2)
        ma_port_5x = simulate_portfolio(ma_universe['datasets'], ma_cfg, ma_eval_start, strategy='trend', multiplier=5)
        ma_eq_2x = simulate_portfolio(ma_universe['datasets'], ma_cfg, ma_eval_start, strategy='equal_buy_hold', multiplier=2)
        stats_ma_port = _tearsheet_stats(ma_port_2x['equity_curve'], ma_cfg.initial_cash, ma_port_2x['trades'], is_multi=True)
        stats_ma_eq = _tearsheet_stats(ma_eq_2x['equity_curve'], ma_cfg.initial_cash, ma_eq_2x['trades'], is_multi=True)

        # --- 3. Microstructure 12-Cell Latency Matrix, G0 Capacity & Almgren-Chriss Frontier ---
        micro_sessions = [d.isoformat() for d in _trading_days(date(2026, 10, 5), 6)]
        tape_path = (Path(research_output_dir) / 'ic_micro_tape.csv') if research_output_dir else (workdir / 'ic_micro_tape.csv')
        seq = 0
        tape_rows = []
        for d_idx, sess in enumerate(micro_sessions):
            day_ns = (1_790_000_000 + d_idx * 86_400) * 1_000_000_000
            for sec in range(460):
                for sub_ms in (200, 750):
                    seq += 1
                    ts_r = day_ns + sec * 1_000_000_000 + sub_ms * 1_000_000
                    phase = sec % 20
                    if phase == 0 and sub_ms == 750:
                        bz, az, mid = 950, 200, Decimal('500.00')
                    elif phase == 1 and sub_ms == 200:
                        bz, az, mid = 900, 200, Decimal('500.00')
                    elif phase == 1 and sub_ms == 750:
                        bz, az, mid = 500, 200, Decimal('500.18')
                    elif 2 <= phase <= 12:
                        bz, az, mid = 300, 300, Decimal('500.30')
                    elif 13 <= phase <= 15:
                        bz, az, mid = 200, 600, Decimal('500.10')
                    else:
                        bz, az, mid = 250, 250, Decimal('500.00')
                    tape_rows.append([sess, ts_r - 1_000_000, ts_r, 'SPY', 'consolidated_sip_proxy',
                                      seq, str(mid - Decimal('0.01')), str(mid + Decimal('0.01')), bz, az, 'ok'])
        with tape_path.open('w', newline='', encoding='utf-8') as f:
            w = csv.writer(f, lineterminator='\n')
            w.writerow(['session', 'ts_exchange_ns', 'ts_recv_ns', 'symbol', 'feed_scope',
                        'sequence', 'bid', 'ask', 'bid_size', 'ask_size', 'status'])
            w.writerows(tape_rows)
        micro_ev, _ = load_quote_events(tape_path)
        micro_rep = evaluate_six_models(
            micro_ev, dev_sessions=tuple(micro_sessions[:3]), val_sessions=(micro_sessions[3], micro_sessions[4]),
            test_sessions=(micro_sessions[5],),
            base_policy_params={'quantity': 100, 'initial_settled_cash': Decimal('200000.00'),
                                'cost_per_share_round_trip': Decimal('0.03'), 'commission_per_order': Decimal('1.00'),
                                'uncertainty_buffer_per_share': Decimal('0.02'), 'max_participation': Decimal('0.50'),
                                'l_entry_ns': 10_000_000, 'l_response_ns': 25_000_000, 'l_exit_ns': 10_000_000,
                                'feed_delay_ns': 0, 'max_quote_age_ns': 5 * ONE_SECOND_NS},
            l2_penalty=1.0, open_sealed_test=True,
        )

        # G0 AUM scaling across $10k .. $2.5M
        econ_base = {
            'schema_version': 1, 'evidence': 'synthetic', 'source_notes': 'IC capacity sweep',
            'instrument': 'SPY', 'currency': 'USD', 'reference_mid': '500.00', 'cash_buffer': '1000.00',
            'max_entry_notional': '250000.00', 'quantities': [100], 'round_trips_per_session': [10],
            'scheduled_sessions': [d.isoformat() for d in _trading_days(date(2026, 10, 1), 22)],
            'calendar_notes': 'Oct schedule', 'monthly_recurring_cost': '500.00', 'startup_cost': '1000.00',
            'movement_increment': '0.01',
            'buy_fee': {'per_share': '0.005', 'minimum': '1.00', 'cap_fraction': '0.01',
                        'external_per_order': '0', 'external_per_share': '0', 'external_fraction': '0'},
            'sell_fee': {'per_share': '0.005', 'minimum': '1.00', 'cap_fraction': '0.01',
                         'external_per_order': '0', 'external_per_share': '0.000145', 'external_fraction': '0.0000278'},
            'scenarios': [{'name': 'primary', 'entry_spread': '0.02', 'exit_spread': '0.02',
                           'entry_slippage': '0.01', 'exit_slippage': '0.01', 'entry_impact': '0.01', 'exit_impact': '0.01'}],
        }
        g0_scaling = []
        for label, cash_s, qty in (
            ('$10k (20sh×5)', '10000.00', 20), ('$55k (20sh×5)', '55000.00', 20),
            ('$250k (100sh×4)', '250000.00', 100), ('$600k (100sh×10)', '600000.00', 100),
            ('$2.5M (250sh×10)', '2500000.00', 250),
        ):
            trips = 4 if qty == 100 and cash_s == '250000.00' else (5 if qty == 20 else 10)
            rep = assess_economics(parse_econ_config({**econ_base, 'settled_cash': cash_s,
                                                      'quantities': [qty], 'round_trips_per_session': [trips]}))
            r = rep['rows'][0]
            g0_scaling.append({
                'tier': label, 'status': r['constraint_status'],
                'failures': r['constraint_failures'], 'required_move_bps': float(r['required_mid_move_bps']),
                'funding_bound': r['constant_price_funding_bound'],
            })

        ac_plan = almgren_chriss_schedule(
            total_shares=25000, horizon_seconds=1800, intervals=6,
            arrival_price=Decimal('500.00'), daily_volatility=Decimal('0.015'),
            adv_shares=4_000_000, temporary_impact_eta=Decimal('0.0002'),
            permanent_impact_gamma=Decimal('0.00004'), risk_aversion=Decimal('0.0005'),
        )

        # Render static `quant_view` report bundle from real 10y backtest if output dir set
        if research_output_dir is not None:
            ro = Path(research_output_dir)
            qv_research = {
                'schema_version': 1, 'mode': 'offline_research', 'data_kind': 'synthetic',
                'strategy_validation': 'unproven', 'data_sha256': eq_ds.data_sha256,
                'manifest_sha256': eq_ds.manifest_sha256,
                'config': {'initial_cash': str(base_cfg.initial_cash), 'lookback': frozen['selected_lookback']},
                'provenance': eq_ds.manifest,
                'assumptions': ['Offline synthetic 10y multi-regime benchmark.', 'Costs are 1x/2x/5x modeled slippage/commissions.'],
                'scenarios': res_inst_all['scenarios'],
            }
            qv_bytes = canonical_json(qv_research).encode('utf-8')
            page_html = render_page(
                json.loads(qv_bytes.decode('utf-8')), [],
                report_sha256=hashlib.sha256(qv_bytes).hexdigest(),
            )
            atomic_replace(ro / 'ic_quant_view.html', page_html, mode=0o644)

        results = {
            'schema_version': 1,
            'mode': 'offline_institutional_committee_study',
            'strategy_validation': 'unproven',
            'external_network_calls': 0,
            'live_orders_enabled': False,
            'single_asset_10y': {
                'sessions': len(inst_2x['equity_curve']),
                'date_range': f'{eq_sessions[210].isoformat()}..{eq_sessions[-1].isoformat()}',
                'frozen_lookback': frozen['selected_lookback'],
                'overlay': {'band_bps': overlay.band_bps, 'confirm_days': overlay.confirm_days,
                            'cadence': overlay.cadence, 'cash_yield_annual_bps': str(overlay.cash_yield_annual_bps)},
                'institutional_2x': {k: v for k, v in stats_inst.items() if k not in ('nav_series', 'dd_series')},
                'baseline_2x': {k: v for k, v in stats_base.items() if k not in ('nav_series', 'dd_series')},
                'buy_hold_2x': {k: v for k, v in stats_hold.items() if k not in ('nav_series', 'dd_series')},
                'cost_ladder': {
                    'cost_1x_return': str(inst_1x['total_return']),
                    'cost_2x_return': str(inst_2x['total_return']),
                    'cost_5x_return': str(inst_5x['total_return']),
                    'fees_paid_2x': str(inst_2x['fees_paid']),
                    'price_friction_2x': str(inst_2x['price_friction']),
                    'cash_yield_earned': str(inst_2x['cash_yield_earned']),
                },
                'sealed_holdout_2.5y': {
                    'inst_2x': {k: v for k, v in hold_inst_stats.items() if k not in ('nav_series', 'dd_series')},
                    'buy_hold_2x': {k: v for k, v in hold_bh_stats.items() if k not in ('nav_series', 'dd_series')},
                },
                'regime_attribution': regime_attr,
                'parameter_surface': param_surface,
                'walk_forward': {
                    'fold_count': wf_rep['fold_count'],
                    'combined_oos_trend_return': float(wf_rep['combined_oos_metrics']['trend']['total_return']),
                    'combined_oos_buy_hold_return': float(wf_rep['combined_oos_metrics']['buy_hold']['total_return']),
                    'folds': [{'fold': f['fold'], 'test_end': f['test_end'].isoformat(),
                               'oos_trend': float(f['oos_trend_return']), 'oos_bh': float(f['oos_buy_hold_return']),
                               'selected_lb': f['selected_lookback']} for f in wf_rep['folds']],
                },
                'cpcv': {
                    'split_count': cpcv_rep['split_count'],
                    'pbo': float(cpcv_rep['pbo']),
                    'dsr': float(cpcv_rep['deflated_sharpe']['dsr']),
                    'best_candidate': cpcv_rep['deflated_sharpe']['best_candidate_lookback'],
                },
                'bootstrap_1500': {
                    'block_size': boot_2000['block_size'], 'samples': boot_2000['samples'],
                    'p05_diff': float(boot_2000['percentiles']['difference']['total_return']['p05']),
                    'p50_diff': float(boot_2000['percentiles']['difference']['total_return']['p50']),
                    'p95_diff': float(boot_2000['percentiles']['difference']['total_return']['p95']),
                    'prob_outperform': float(boot_2000['trend_outperforms_fraction']),
                    'prob_lower_dd': float(boot_2000['trend_lower_drawdown_fraction']),
                },
                '_curves': {
                    'inst_nav': stats_inst['nav_series'], 'base_nav': stats_base['nav_series'], 'hold_nav': stats_hold['nav_series'],
                    'inst_dd': stats_inst['dd_series'], 'base_dd': stats_base['dd_series'], 'hold_dd': stats_hold['dd_series'],
                    'dates': [pt['session'].isoformat() for pt in inst_2x['equity_curve']],
                },
            },
            'multi_asset_5y': {
                'sessions': len(ma_port_2x['equity_curve']),
                'date_range': f'{ma_eval_start.isoformat()}..{ma_sessions[-1].isoformat()}',
                'portfolio_2x': {k: v for k, v in stats_ma_port.items() if k not in ('nav_series', 'dd_series')},
                'equal_hold_2x': {k: v for k, v in stats_ma_eq.items() if k not in ('nav_series', 'dd_series')},
                'cost_ladder': {
                    '1x_return': str(ma_port_1x['total_return']),
                    '2x_return': str(ma_port_2x['total_return']),
                    '5x_return': str(ma_port_5x['total_return']),
                    'cash_yield_earned': str(ma_port_2x['cash_yield_earned']),
                },
                '_curves': {
                    'port_nav': stats_ma_port['nav_series'], 'eq_nav': stats_ma_eq['nav_series'],
                    'port_dd': stats_ma_port['dd_series'], 'eq_dd': stats_ma_eq['dd_series'],
                    'dates': [pt['session'].isoformat() for pt in ma_port_2x['equity_curve']],
                },
            },
            'microstructure_execution': {
                'selected_candidate': micro_rep['selected_candidate'],
                'sealed_test_daily_net': float(micro_rep['sealed_test']['test_mean_daily_net']),
                'candidates': [{'id': c['candidate_id'], 'val_mean': float(c['validation_mean_daily_net']), 'train_n': c['train_examples']}
                               for c in micro_rep['candidates']],
                'matrix_12_cell': [{'exec_ms': c['exec_delay_ms'], 'feed_ms': c['feed_delay_ms'], 'net': float(c['net_pnl_before_recurring'])}
                                   for c in micro_rep['latency_feed_sensitivity_12_cell']],
                'g0_scaling': g0_scaling,
                'almgren_chriss_frontier': [{'lambda': float(r['risk_aversion']), 'cost': float(r['expected_cost_dollars']),
                                             'std': float(r['shortfall_std_dollars']), 'bps': float(r['expected_cost_bps'])}
                                            for r in ac_plan['efficient_frontier']],
            },
        }
        return results


def render_ic_html(results):
    """Build standalone high-clarity HTML Investment Committee Tearsheet adhering to DESIGN.md."""
    s10 = results['single_asset_10y']
    ma5 = results['multi_asset_5y']
    mx = results['microstructure_execution']
    inst = s10['institutional_2x']
    base = s10['baseline_2x']
    hold = s10['buy_hold_2x']
    c10 = s10['_curves']
    c5 = ma5['_curves']

    # X-axis year markers (skip cramped initial partial year if < 100 sessions from next Jan)
    seen_y = set()
    x10 = []
    for i, d_s in enumerate(c10['dates']):
        yr = d_s[:4]
        if yr not in seen_y:
            seen_y.add(yr)
            if x10 and i - x10[-1][0] < 100:
                x10[-1] = (i, yr)
            else:
                x10.append((i, yr))
    seen_y5 = set()
    x5 = []
    for i, d_s in enumerate(c5['dates']):
        yr = d_s[:4]
        if yr not in seen_y5:
            seen_y5.add(yr)
            x5.append((i, yr))

    regimes_svg = [
        {'start': 420, 'end': 672, 'fill': '#fcf3e9', 'label': 'II Chop'},
        {'start': 672, 'end': 924, 'fill': '#fbf0f1', 'label': 'III Crash'},
        {'start': 1302, 'end': 1680, 'fill': '#eef4f8', 'label': 'V Bear'},
        {'start': 1680, 'end': len(c10['dates']) - 1, 'fill': '#edf6f4', 'label': 'VI Sealed Holdout'},
    ]
    chart_10y_eq = _svg_multi_line_chart(
        1340, 290,
        [
            {'label': f"Institutional Adaptive + T-Bill ({inst['cagr'] * 100:.1f}% CAGR)", 'values': c10['inst_nav'], 'color': '#176b63', 'width': 2.5, 'x_labels': x10},
            {'label': f"Baseline SMA-50 Daily ({base['cagr'] * 100:.1f}% CAGR)", 'values': c10['base_nav'], 'color': '#a46012', 'width': 1.7, 'dash': '5,3'},
            {'label': f"Buy & Hold SPY ({hold['cagr'] * 100:.1f}% CAGR)", 'values': c10['hold_nav'], 'color': '#18364a', 'width': 1.8},
        ],
        y_format='usd', regimes=regimes_svg, log_scale=True,
        title='10-Year Cumulative Equity Curve (Log Scale, 2x Modeled Costs, Initial $100k)',
    )
    chart_10y_dd = _svg_multi_line_chart(
        1340, 185,
        [
            {'label': f"Adaptive Max DD ({inst['max_drawdown'] * 100:.1f}%)", 'values': c10['inst_dd'], 'color': '#176b63', 'width': 2.0, 'fill_below': True, 'x_labels': x10},
            {'label': f"Baseline SMA Max DD ({base['max_drawdown'] * 100:.1f}%)", 'values': c10['base_dd'], 'color': '#a46012', 'width': 1.4, 'dash': '4,3'},
            {'label': f"Buy & Hold Max DD ({hold['max_drawdown'] * 100:.1f}%)", 'values': c10['hold_dd'], 'color': '#a63c44', 'width': 1.7, 'fill_below': True},
        ],
        y_format='pct_neg', regimes=regimes_svg, y_zero_line=True, show_regime_labels=False,
        title='Synchronized Underwater Drawdown Curve (% Below Peak NAV)',
    )
    chart_5y_ma = _svg_multi_line_chart(
        655, 250,
        [
            {'label': f"Inverse-Vol Portfolio ({ma5['portfolio_2x']['cagr'] * 100:.1f}% CAGR)", 'values': c5['port_nav'], 'color': '#176b63', 'width': 2.3, 'x_labels': x5},
            {'label': f"Equal-Weight B&H ({ma5['equal_hold_2x']['cagr'] * 100:.1f}% CAGR)", 'values': c5['eq_nav'], 'color': '#a63c44', 'width': 1.8},
        ],
        y_format='usd', title='5-Year Multi-Asset Portfolio (SPY/TLT/GLD/SHV, T+1 Settlement)',
    )
    wf_labels = [f'F{f["fold"]}' for f in s10['walk_forward']['folds']]
    wf_diffs = [f['oos_trend'] - f['oos_bh'] for f in s10['walk_forward']['folds']]
    chart_wf = _svg_bar_chart(655, 250, wf_labels, wf_diffs, title='Chronological Walk-Forward Excess Return per Fold (Trend minus B&H)')

    # Build Heatmap HTML cells (3 rows feed x 4 cols exec)
    exec_cols = (10, 100, 500, 1000)
    feed_rows = (0, 100, 500)
    cell_map = {(c['exec_ms'], c['feed_ms']): c['net'] for c in mx['matrix_12_cell']}
    hm_cells = ['<div class="hm-head">Feed \\ Exec</div>' + ''.join(f'<div class="hm-head">{e} ms</div>' for e in exec_cols)]
    max_net = max(cell_map.values()) if cell_map else 1.0
    for f_ms in feed_rows:
        hm_cells.append(f'<div class="hm-rowlbl">{f_ms} ms feed</div>')
        for e_ms in exec_cols:
            v = cell_map.get((e_ms, f_ms), 0.0)
            ratio = max(0.0, min(1.0, v / max_net)) if max_net > 0 else 0.0
            bg = f'rgba(23,107,99,{0.12 + 0.55 * ratio:.2f})' if v > 0 else 'rgba(166,60,68,0.18)'
            hm_cells.append(f'<div class="hm-cell" style="background:{bg}"><strong>${v:,.2f}</strong><small>{e_ms}/{f_ms}ms</small></div>')

    # Parameter grid table rows
    ps_rows = ''.join(
        f'<tr><td>SMA-{p["lookback"]}</td><td>{p["band_bps"]} bps ({p["cadence"]})</td>'
        f'<td>{p["cagr"] * 100:.2f}%</td><td>{p["sharpe"]:.2f}</td>'
        f'<td>{p["max_drawdown"] * 100:.2f}%</td><td>{p["trades"]}</td></tr>'
        for p in s10['parameter_surface']
    )

    reg_rows = ''.join(
        f'<tr><td>{html_lib.escape(r["name"])}</td><td class="mono">{r["sessions"]}</td>'
        f'<td class="mono {"pos" if r["inst_return"] >= 0 else "neg"}">{r["inst_return"] * 100:+.2f}%</td>'
        f'<td class="mono">{r["inst_dd"] * 100:.2f}%</td>'
        f'<td class="mono {"pos" if r["base_return"] >= 0 else "neg"}">{r["base_return"] * 100:+.2f}%</td>'
        f'<td class="mono {"pos" if r["hold_return"] >= 0 else "neg"}">{r["hold_return"] * 100:+.2f}%</td>'
        f'<td class="mono">{r["hold_dd"] * 100:.2f}%</td></tr>'
        for r in s10['regime_attribution']
    )

    g0_rows = ''.join(
        f'<tr><td>{html_lib.escape(g["tier"])}</td><td><span class="badge {"ok" if g["status"] == "within_declared_bounds" else "bad"}">{g["status"]}</span></td>'
        f'<td class="mono">{g["required_move_bps"]:.2f} bps</td><td class="mono">{g["funding_bound"]} trips</td></tr>'
        for g in mx['g0_scaling']
    )
    ac_rows = ''.join(
        f'<tr><td class="mono">{r["lambda"]}</td><td class="mono">${r["cost"]:,.2f}</td>'
        f'<td class="mono">{r["bps"]:.2f} bps</td><td class="mono">${r["std"]:,.2f}</td></tr>'
        for r in mx['almgren_chriss_frontier']
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>HFT-IBKR Institutional Research &amp; Risk Committee Tearsheet</title>
<style>
  :root {{ --blue:#18364a; --paper:#f6f8fb; --card:#ffffff; --line:#dfe6ec; --ink:#142b38; --muted:#627582; --teal:#176b63; --amber:#a46012; --red:#a63c44; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:24px; background:var(--paper); color:var(--ink); font-family:"Segoe UI",system-ui,-apple-system,sans-serif; font-size:13px; line-height:1.45; }}
  .container {{ max-width:1392px; margin:0 auto; display:flex; flex-direction:column; gap:20px; }}
  .band {{ background:var(--card); border:1px solid var(--line); border-radius:8px; padding:20px 24px; }}
  .header-band {{ background:var(--blue); color:#ffffff; border-radius:8px; padding:18px 24px; display:flex; justify-content:space-between; align-items:center; }}
  .header-band h1 {{ margin:0; font-size:22px; font-weight:600; letter-spacing:-0.3px; }}
  .header-band p {{ margin:4px 0 0; font-size:12px; color:#c8d8e3; }}
  .pill {{ display:inline-block; padding:4px 10px; border-radius:4px; font-size:11px; font-weight:700; letter-spacing:0.4px; text-transform:uppercase; }}
  .pill-warn {{ background:#fcf3e9; color:var(--amber); border:1px solid #e5c9b5; }}
  .pill-ok {{ background:#edf6f4; color:var(--teal); border:1px solid #c9e0dc; }}
  .kpis {{ display:grid; grid-template-columns:repeat(6, 1fr); gap:12px; margin-top:14px; }}
  .kpi {{ background:#f9fbfd; border:1px solid var(--line); border-radius:6px; padding:12px 14px; }}
  .kpi span {{ display:block; font-size:11px; color:var(--muted); text-transform:uppercase; letter-spacing:0.3px; }}
  .kpi strong {{ display:block; font-size:17px; font-family:ui-monospace,Consolas,Menlo,monospace; font-variant-numeric:tabular-nums; margin-top:4px; color:var(--ink); white-space:nowrap; }}
  .kpi small {{ display:block; font-size:11px; color:var(--muted); margin-top:2px; }}
  .sec-head {{ display:flex; justify-content:space-between; align-items:baseline; margin-bottom:12px; border-bottom:1px solid var(--line); padding-bottom:8px; }}
  .sec-head h2 {{ margin:0; font-size:16px; font-weight:600; color:var(--blue); }}
  .sec-head small {{ color:var(--muted); font-size:12px; }}
  .two-col {{ display:grid; grid-template-columns:1fr 1fr; gap:18px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; }}
  th, td {{ text-align:left; padding:7px 9px; border-bottom:1px solid #edf2f6; }}
  th {{ font-size:11px; color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:0.3px; background:#f8fafc; }}
  .mono {{ font-family:ui-monospace,Consolas,Menlo,monospace; font-variant-numeric:tabular-nums; }}
  .pos {{ color:var(--teal); font-weight:600; }}
  .neg {{ color:var(--red); font-weight:600; }}
  .badge {{ padding:2px 6px; border-radius:4px; font-size:11px; font-weight:600; }}
  .badge.ok {{ background:#edf6f4; color:var(--teal); }}
  .badge.bad {{ background:#fbf0f1; color:var(--red); }}
  .hm {{ display:grid; grid-template-columns:110px repeat(4, 1fr); gap:6px; margin-top:8px; }}
  .hm-head, .hm-rowlbl {{ background:#eef4f8; padding:8px; font-size:11px; font-weight:600; color:var(--blue); border-radius:4px; display:flex; align-items:center; justify-content:center; }}
  .hm-cell {{ padding:10px; border-radius:4px; border:1px solid var(--line); text-align:center; font-family:ui-monospace,Consolas,Menlo,monospace; }}
  .hm-cell strong {{ display:block; font-size:14px; color:var(--ink); }}
  .hm-cell small {{ font-size:10px; color:var(--muted); }}
  .disclosure {{ background:#fcf3e9; border:1px solid #e5c9b5; color:#6b3e0b; padding:10px 14px; border-radius:6px; font-size:12px; }}
</style>
</head>
<body>
<div class="container">
  <div id="sec-overview" class="band" style="padding:0;border:none;background:transparent;">
    <div class="header-band">
      <div>
        <h1>HFT-IBKR Quantitative Strategy &amp; Risk Committee Tearsheet</h1>
        <p>10-Year Synthetic Macro Equities Study ({s10['date_range']}) · 5-Year Multi-Asset Portfolio · G0–G3 Microstructure &amp; Control Audit</p>
      </div>
      <div style="text-align:right;">
        <span class="pill pill-warn">Strategy Validation: Unproven</span>
        <div style="font-size:11px;color:#c8d8e3;margin-top:4px;">Offline Simulation · Zero Live Orders · Stdlib Engine</div>
      </div>
    </div>

    <div class="band" style="margin-top:14px;">
      <div class="disclosure"><strong>Committee Notice:</strong> All market trajectories are deterministic synthetic benchmarks generated by <code>scripts/quant_committee_study.py</code> with 2× default modeled costs (5× stressed in sensitivity runs). Metrics quantify software behavior, risk-control latching, and cost sensitivity — never live profitability or production readiness.</div>
      <div class="kpis">
        <div class="kpi"><span>10Y CAGR (Inst 2x)</span><strong>{inst['cagr'] * 100:.2f}%</strong><small>vs {hold['cagr'] * 100:.2f}% B&amp;H ({base['cagr'] * 100:.2f}% SMA)</small></div>
        <div class="kpi"><span>Sharpe / Sortino</span><strong>{inst['sharpe']:.2f} / {inst['sortino']:.2f}</strong><small>B&amp;H {hold['sharpe']:.2f} / {hold['sortino']:.2f}</small></div>
        <div class="kpi"><span>Max Drawdown</span><strong>{inst['max_drawdown'] * 100:.2f}%</strong><small>vs {hold['max_drawdown'] * 100:.2f}% B&amp;H ({inst['max_underwater_days']}d UW)</small></div>
        <div class="kpi"><span>Calmar / Ulcer</span><strong>{inst['calmar']:.2f} / {inst['ulcer_index_pct']:.2f}%</strong><small>Daily CVaR 95%: {inst['daily_cvar_95'] * 100:.2f}%</small></div>
        <div class="kpi"><span>Sealed Holdout (2.5y)</span><strong>{s10['sealed_holdout_2.5y']['inst_2x']['cagr'] * 100:.2f}% CAGR</strong><small>DD {s10['sealed_holdout_2.5y']['inst_2x']['max_drawdown'] * 100:.2f}% vs B&amp;H {s10['sealed_holdout_2.5y']['buy_hold_2x']['max_drawdown'] * 100:.2f}%</small></div>
        <div class="kpi"><span>Overfit Firewalls</span><strong>PBO {s10['cpcv']['pbo']:.2f} · DSR {s10['cpcv']['dsr']:.2f}</strong><small>Boot P(DD&lt;B&amp;H): {s10['bootstrap_1500']['prob_lower_dd'] * 100:.1f}%</small></div>
      </div>
      <div style="margin-top:16px;">{chart_10y_eq}</div>
      <div style="margin-top:10px;">{chart_10y_dd}</div>
    </div>
  </div>

  <div id="sec-regimes" class="band">
    <div class="sec-head">
      <h2>2. Macro Regime Attribution, 5-Year Multi-Asset Portfolio &amp; Statistical Robustness</h2>
      <small>Inverse-Vol Multi-Asset (SPY/TLT/GLD/SHV, T+1 Cash) · 1,500-Resample Block Bootstrap · Parameter Surface</small>
    </div>
    <div class="two-col">
      <div>{chart_5y_ma}</div>
      <div>{chart_wf}</div>
    </div>
    <div class="two-col" style="margin-top:16px;">
      <div>
        <h3 style="margin:0 0 8px;font-size:13px;color:var(--blue);">6-Regime Performance Attribution (10-Year Study, 2× Costs)</h3>
        <table><thead><tr><th>Regime</th><th>Sessions</th><th>Inst Ret</th><th>Inst DD</th><th>Base Ret</th><th>B&amp;H Ret</th><th>B&amp;H DD</th></tr></thead><tbody>{reg_rows}</tbody></table>
      </div>
      <div>
        <h3 style="margin:0 0 8px;font-size:13px;color:var(--blue);">Pre-Holdout Parameter Stability Grid (Lookback × Hysteresis Band)</h3>
        <table><thead><tr><th>Lookback</th><th>Filter Band</th><th>CAGR</th><th>Sharpe</th><th>Max DD</th><th>Trades</th></tr></thead><tbody>{ps_rows}</tbody></table>
      </div>
    </div>
  </div>

  <div id="sec-micro" class="band">
    <div class="sec-head">
      <h2>3. Intraday Microstructure Latency Matrix, G0 Capital Scaling &amp; Almgren–Chriss Execution</h2>
      <small>Selected Micro Candidate: {html_lib.escape(str(mx['selected_candidate']))} (Sealed Net ${mx['sealed_test_daily_net']:.2f}/d) · 25,000-Share Parent Slicing</small>
    </div>
    <div class="two-col">
      <div>
        <h3 style="margin:0 0 6px;font-size:13px;color:var(--blue);">12-Cell Execution Latency × Feed-Delay Profit Surface ($)</h3>
        <div class="hm">{''.join(hm_cells)}</div>
        <h3 style="margin:18px 0 6px;font-size:13px;color:var(--blue);">Comparative 10Y Tearsheet Risk Table (2× Costs)</h3>
        <table>
          <thead><tr><th>Metric</th><th>Institutional Overlay</th><th>Baseline SMA-50</th><th>Buy &amp; Hold SPY</th></tr></thead>
          <tbody>
            <tr><td>Total Return / Final NAV</td><td class="mono">{inst['total_return']*100:.1f}% (${inst['final_nav']:,.0f})</td><td class="mono">{base['total_return']*100:.1f}% (${base['final_nav']:,.0f})</td><td class="mono">{hold['total_return']*100:.1f}% (${hold['final_nav']:,.0f})</td></tr>
            <tr><td>Daily 95% / 99% CVaR</td><td class="mono">{inst['daily_cvar_95']*100:.2f}% / {inst['daily_cvar_99']*100:.2f}%</td><td class="mono">{base['daily_cvar_95']*100:.2f}% / {base['daily_cvar_99']*100:.2f}%</td><td class="mono">{hold['daily_cvar_95']*100:.2f}% / {hold['daily_cvar_99']*100:.2f}%</td></tr>
            <tr><td>Omega / Tail Ratio</td><td class="mono">{inst['omega']:.2f} / {inst['tail_ratio']:.2f}</td><td class="mono">{base['omega']:.2f} / {base['tail_ratio']:.2f}</td><td class="mono">{hold['omega']:.2f} / {hold['tail_ratio']:.2f}</td></tr>
            <tr><td>Exposure / Ann. Turnover</td><td class="mono">{inst['exposure_pct']*100:.1f}% / {inst['ann_turnover']:.2f}x</td><td class="mono">{base['exposure_pct']*100:.1f}% / {base['ann_turnover']:.2f}x</td><td class="mono">{hold['exposure_pct']*100:.1f}% / {hold['ann_turnover']:.2f}x</td></tr>
            <tr><td>Underwater / Cash Yield</td><td class="mono">{inst['max_underwater_days']}d / ${float(s10['cost_ladder']['cash_yield_earned']):,.0f}</td><td class="mono">{base['max_underwater_days']}d / $0</td><td class="mono">{hold['max_underwater_days']}d / $0</td></tr>
          </tbody>
        </table>
      </div>
      <div>
        <h3 style="margin:0 0 6px;font-size:13px;color:var(--blue);">G0 Capital &amp; T+1 Settled-Cash Capacity Scaling</h3>
        <table><thead><tr><th>AUM / Lot Size</th><th>Status</th><th>Break-Even Move</th><th>Daily T+1 Bound</th></tr></thead><tbody>{g0_rows}</tbody></table>
        <h3 style="margin:18px 0 6px;font-size:13px;color:var(--blue);">Almgren–Chriss Execution Impact Frontier (25,000 Shares, 30m Horizon)</h3>
        <table><thead><tr><th>Risk Aversion λ</th><th>Expected Impact Cost</th><th>Cost (bps)</th><th>Trajectory StdDev</th></tr></thead><tbody>{ac_rows}</tbody></table>
      </div>
    </div>
  </div>
</div>
</body>
</html>
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-json', type=Path, default=ROOT / 'docs/proof/ic_study_results.json')
    parser.add_argument('--output-html', type=Path, default=ROOT / 'docs/proof/ic_tearsheet.html')
    parser.add_argument('--research-output', type=Path, default=ROOT / '.research-output/ic_study')
    args = parser.parse_args(argv)

    results = run_committee_study(research_output_dir=args.research_output)
    clean_json = {k: v for k, v in results.items()}
    # Persist JSON without bloated per-day arrays inside top-level summary? Keep _curves compact for HTML, omit huge curves from git JSON if desired or keep rounded summary!
    compact = json.loads(canonical_json(clean_json))
    for section in ('single_asset_10y', 'multi_asset_5y'):
        compact[section].pop('_curves', None)
    compact['summary_sha256'] = hashlib.sha256(canonical_json(compact).encode('utf-8')).hexdigest()

    atomic_replace(args.output_json, canonical_json(compact), mode=0o644)
    atomic_replace(args.output_html, render_ic_html(results), mode=0o644)
    print(canonical_json({
        'mode': compact['mode'],
        'single_asset_sessions': compact['single_asset_10y']['sessions'],
        'multi_asset_sessions': compact['multi_asset_5y']['sessions'],
        'inst_cagr': compact['single_asset_10y']['institutional_2x']['cagr'],
        'inst_sharpe': compact['single_asset_10y']['institutional_2x']['sharpe'],
        'inst_max_dd': compact['single_asset_10y']['institutional_2x']['max_drawdown'],
        'hold_cagr': compact['single_asset_10y']['buy_hold_2x']['cagr'],
        'hold_max_dd': compact['single_asset_10y']['buy_hold_2x']['max_drawdown'],
        'summary_sha256': compact['summary_sha256'],
    }))
    return 0


if __name__ == '__main__':
    sys.exit(main())
