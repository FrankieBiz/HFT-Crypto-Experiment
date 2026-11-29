"""Deterministic offline Market-Condition Stress & System Proof Suite.

Exercises every subsystem in this repository across realistic synthetic market
regimes, adverse microstructure/liquidity scenarios, and fail-closed control/risk/
reconciliation fault injections without network calls, credentials, or
third-party dependencies.

All regimes here are synthetic software and risk-control proofs; nothing in this
script proves live strategy profitability or production readiness.
"""

import argparse
from contextlib import contextmanager
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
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
from quant_data.alpaca import DATA_URL
from quant_data.bundle import prepare_bundle, prepare_universe_bundle, read_bundle, read_universe_bundle
from quant_economics.inputs import parse_config as parse_econ_config
from quant_economics.model import assess as assess_economics
from quant_evidence.assessment import assess as assess_evidence
from quant_evidence.inputs import parse_input as parse_evidence_input
from quant_execution.almgren_chriss import almgren_chriss_schedule, analyze_shortfall, slice_shadow_proposal
from quant_microstructure.data import load_quote_events
from quant_microstructure.evaluate import evaluate_six_models
from quant_microstructure.features import ONE_SECOND_NS, build_grid_observations
from quant_microstructure.intake import convert_alpaca_quotes
from quant_research.backtest import run_research
from quant_research.config import AdaptiveOverlay, parse_config as parse_research_config
from quant_research.evaluation import (
    evaluate_registered,
    freeze_selection,
    parse_protocol,
    release_holdout,
)
from quant_research.experiments import ExperimentRegistry
from quant_research.portfolio import parse_portfolio_config, run_multi_asset_research
from quant_research.robustness import cpcv_evaluate, walk_forward_diagnostics
from quant_session.inputs import parse_schedule, parse_snapshot
from quant_session.ledger import DecisionLedger
from quant_session.paper_loop import run_closed_loop_paper_session
from quant_session.portfolio_planner import MultiAssetLedger, parse_portfolio_snapshot
from quant_session.readiness import verify_readiness
from quant_session.study_recovery import recover_study

PACKAGES = (
    'quant_core',
    'quant_data',
    'quant_research',
    'quant_economics',
    'quant_evidence',
    'quant_microstructure',
    'quant_execution',
    'quant_control',
    'quant_broker',
    'quant_session',
    'quant_view',
    'quant_app',
    'quant_local',
)

CENT = Decimal('0.01')


def _trading_days(start_day, count):
    days = []
    cur = start_day
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _q(val):
    return val.quantize(CENT)


def _bars_from_daily_bps(start_day, start_price, steps_bps_and_vol, *, base_open_gap_bps=0):
    """Build deterministic OHLCV bars from integer bps returns using Decimal math only."""
    sessions = _trading_days(start_day, len(steps_bps_and_vol))
    bars = []
    prev_close = Decimal(start_price)
    for idx, (session, (ret_bps, volume)) in enumerate(zip(sessions, steps_bps_and_vol)):
        gap_bps = base_open_gap_bps if idx > 0 else 0
        open_px = max(Decimal('5.00'), _q(prev_close * (Decimal(10000 + gap_bps) / Decimal(10000))))
        close_px = max(Decimal('5.00'), _q(open_px * (Decimal(10000 + ret_bps) / Decimal(10000))))
        hi_spread = Decimal(max(25, abs(ret_bps) // 2 + 20)) / Decimal(10000)
        lo_spread = Decimal(max(25, abs(ret_bps) // 2 + 20)) / Decimal(10000)
        high_px = _q(max(open_px, close_px) * (Decimal(1) + hi_spread))
        low_px = max(Decimal('1.00'), _q(min(open_px, close_px) * (Decimal(1) - lo_spread)))
        bars.append((session.isoformat(), str(open_px), str(high_px), str(low_px), str(close_px), str(volume)))
        prev_close = close_px
    return sessions, bars


def _write_intake_dir(folder, *, symbol, sessions, bar_rows, dividends=(), kind='synthetic', alpaca_ref=False):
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
        for day in sessions:
            w.writerow([day.isoformat()])
    price_ref = (
        f'{DATA_URL}/v2/stocks/bars feed=iex (synthetic recovery rehearsal for {symbol})'
        if alpaca_ref
        else 'scripts/market_stress_suite.py deterministic generator'
    )
    meta = {
        'schema_version': 1,
        'symbol': symbol,
        'currency': 'USD',
        'kind': kind,
        'price_policy': 'raw_unadjusted',
        'corporate_actions': 'complete_dividends_no_splits',
        'splits_in_interval': False,
        'review_note': f'Synthetic {symbol} stress fixture (offline proof only).',
        'sources': {
            'prices': {
                'name': 'Synthetic stress generator',
                'reference': price_ref,
                'license_reference': 'original synthetic stress fixture; no live market data',
                'retrieved_at': '2026-10-06T00:00:00Z',
            },
            'distributions': {
                'name': 'Synthetic stress generator',
                'reference': 'scripts/market_stress_suite.py',
                'license_reference': 'original synthetic stress fixture',
                'retrieved_at': '2026-10-06T00:00:00Z',
            },
            'calendar': {
                'name': 'Synthetic NYSE weekday calendar',
                'reference': 'scripts/market_stress_suite.py',
                'license_reference': 'original synthetic stress fixture',
                'retrieved_at': '2026-10-06T00:00:00Z',
            },
        },
    }
    (folder / 'metadata.json').write_text(canonical_json(meta), encoding='utf-8')
    return folder


def _build_single_bundle(workdir, name, steps_bps_and_vol, *, start_day=date(2024, 1, 2),
                         start_price='450.00', kind='synthetic', alpaca_ref=False, with_div=True):
    sessions, bar_rows = _bars_from_daily_bps(start_day, start_price, steps_bps_and_vol)
    dividends = []
    if with_div:
        for idx in (60, 125, 190, 255):
            if idx + 3 < len(sessions):
                dividends.append((sessions[idx].isoformat(), '1.65', sessions[idx + 3].isoformat()))
    intake = _write_intake_dir(
        workdir / f'{name}_intake', symbol='SPY', sessions=sessions, bar_rows=bar_rows,
        dividends=dividends, kind=kind, alpaca_ref=alpaca_ref,
    )
    bundle_path = workdir / f'{name}.mqdata'
    prepare_bundle(
        intake / 'prices.csv', intake / 'distributions.csv',
        intake / 'calendar.csv', intake / 'metadata.json', bundle_path,
    )
    return bundle_path, read_bundle(bundle_path), sessions


def _base_research_config(*, lookback=50, max_drawdown='0.18', participation='0.10', initial_cash='250000.00'):
    return parse_research_config({
        'schema_version': 1,
        'mode': 'simulation',
        'symbol': 'SPY',
        'initial_cash': initial_cash,
        'lookback': lookback,
        'target_fraction': '0.95',
        'max_position_fraction': '0.98',
        'max_shares': 2000,
        'max_order_notional': '300000.00',
        'max_drawdown': max_drawdown,
        'participation_limit': participation,
        'costs': {
            'half_spread_bps': '1.0',
            'slippage_bps': '2.0',
            'impact_bps': '1.0',
            'commission_per_share': '0.005',
            'minimum_commission': '1.00',
            'exchange_fee_bps': '0.2',
            'sell_fee_bps': '0.3',
        },
    })


def _check(assertions, name, condition, detail=''):
    passed = bool(condition)
    assertions.append({'name': name, 'passed': passed, 'detail': detail})
    if not passed:
        raise AssertionError(f'Stress assertion failed [{name}]: {detail}')


def _run_single_asset_suite(workdir, assertions):
    cfg = _base_research_config()
    code_id = source_identity(package='quant_research')['source_sha256']
    overlay = AdaptiveOverlay(band_bps=125, confirm_days=3, cadence='weekly_end')

    # Regime 1: Bull expansion (steady positive drift with normal pullbacks)
    rng_bull = random.Random(1001)
    bull_steps = [(14 + rng_bull.randint(-28, 34), 3_000_000) for _ in range(320)]
    _, bull_ds, bull_sess = _build_single_bundle(workdir, 'bull_expansion', bull_steps)
    bull_base = run_research(bull_ds, cfg, bull_sess[60])
    bull_adap = run_research(bull_ds, cfg, bull_sess[60],
                             band_bps=overlay.band_bps, confirm_days=overlay.confirm_days, cadence=overlay.cadence)
    b_s2 = next(s for s in bull_base['scenarios'] if s['cost_multiplier'] == 2)
    a_s2 = next(s for s in bull_adap['scenarios'] if s['cost_multiplier'] == 2)
    _check(assertions, 'bull_trend_and_hold_positive',
           b_s2['trend']['total_return'] > 0 and b_s2['buy_hold']['total_return'] > 0,
           f"trend={b_s2['trend']['total_return']}, bh={b_s2['buy_hold']['total_return']}")

    # Regime 2: Bear crisis (90d calm expansion, then -42% prolonged drawdown, then modest bounce)
    rng_bear = random.Random(1002)
    bear_steps = (
        [(8 + rng_bear.randint(-20, 22), 2_800_000) for _ in range(90)]
        + [(-42 + rng_bear.randint(-45, 25), 4_500_000) for _ in range(150)]
        + [(10 + rng_bear.randint(-30, 35), 3_200_000) for _ in range(80)]
    )
    _, bear_ds, bear_sess = _build_single_bundle(workdir, 'bear_crisis', bear_steps)
    bear_base = run_research(bear_ds, cfg, bear_sess[60])
    bear_adap = run_research(bear_ds, cfg, bear_sess[60],
                             band_bps=overlay.band_bps, confirm_days=overlay.confirm_days, cadence=overlay.cadence)
    be_s2 = next(s for s in bear_base['scenarios'] if s['cost_multiplier'] == 2)
    bea_s2 = next(s for s in bear_adap['scenarios'] if s['cost_multiplier'] == 2)
    _check(assertions, 'bear_crisis_protects_drawdown',
           be_s2['trend']['maximum_drawdown'] < be_s2['buy_hold']['maximum_drawdown'] - Decimal('0.10')
           and be_s2['trend']['total_return'] > be_s2['buy_hold']['total_return'] + Decimal('0.12'),
           f"trend_dd={be_s2['trend']['maximum_drawdown']}, bh_dd={be_s2['buy_hold']['maximum_drawdown']}")

    # Regime 3: Sideways whipsaw chop (16-day +/- triangle waves crossing 50d SMA repeatedly)
    chop_steps = [(10 if i < 65 else (55 if ((i - 65) % 16) < 8 else -56), 2_500_000) for i in range(320)]
    _, chop_ds, chop_sess = _build_single_bundle(workdir, 'sideways_chop', chop_steps, with_div=False)
    chop_base = run_research(chop_ds, cfg, chop_sess[60])
    chop_adap = run_research(chop_ds, cfg, chop_sess[60],
                             band_bps=150, confirm_days=3, cadence='weekly_end')
    ch_b2 = next(s for s in chop_base['scenarios'] if s['cost_multiplier'] == 2)
    ch_a2 = next(s for s in chop_adap['scenarios'] if s['cost_multiplier'] == 2)
    _check(assertions, 'sideways_chop_honest_whipsaw_and_overlay_filter',
           ch_b2['trend']['total_return'] < 0 and ch_a2['trend']['trade_count'] < ch_b2['trend']['trade_count'],
           f"base_ret={ch_b2['trend']['total_return']} base_trades={ch_b2['trend']['trade_count']} adap_trades={ch_a2['trend']['trade_count']}")

    # Regime 4: Single-day -20% flash shock + liquidity collapse (trips halt at close, allows exit, blocks re-entry)
    rng_flash = random.Random(1004)
    flash_steps = []
    for i in range(320):
        if i == 140:
            flash_steps.append((-2050, 12_000))
        elif 141 <= i < 165:
            flash_steps.append((135, 18_000))
        else:
            flash_steps.append((11 + rng_flash.randint(-26, 30), 2_800_000))
    _, flash_ds, flash_sess = _build_single_bundle(workdir, 'vol_spike_flash', flash_steps)
    flash_res = run_research(flash_ds, cfg, flash_sess[60])
    flash_adap = run_research(flash_ds, cfg, flash_sess[60],
                              band_bps=overlay.band_bps, confirm_days=overlay.confirm_days, cadence=overlay.cadence)
    fl_s2 = next(s for s in flash_res['scenarios'] if s['cost_multiplier'] == 2)
    _check(assertions, 'flash_crash_bounded_solvency_and_caps',
           fl_s2['trend']['final']['cash'] >= 0 and fl_s2['trend']['final']['shares'] == 0
           and fl_s2['trend']['halted'] is True and fl_s2['trend']['rejection_count'] > 0,
           f"halted={fl_s2['trend']['halted']} dd={fl_s2['trend']['maximum_drawdown']} rej={fl_s2['trend']['rejection_count']}")

    # Volatility targeting stress check: high pre-entry realized vol throttles exposure before downturn
    vt_steps = [((-320 if i % 2 == 0 else 335) if 15 <= i < 40 else (20 if i < 65 else -120), 2_800_000) for i in range(90)]
    _, vt_ds, vt_sess = _build_single_bundle(workdir, 'vol_target_throttle', vt_steps, with_div=False)
    vt_cfg = _base_research_config(lookback=20, max_drawdown='0.35')
    vt_plain = next(s['trend'] for s in run_research(vt_ds, vt_cfg, vt_sess[42])['scenarios'] if s['cost_multiplier'] == 2)
    vt_scaled = next(s['trend'] for s in run_research(vt_ds, vt_cfg, vt_sess[42], target_vol_annual=Decimal('0.12'), vol_lookback=20)['scenarios'] if s['cost_multiplier'] == 2)
    _check(assertions, 'causal_vol_targeting_de_risks_turbulent_entry',
           vt_scaled['target_vol_annual'] == Decimal('0.12') and vt_scaled['maximum_drawdown'] < vt_plain['maximum_drawdown'],
           f"plain_dd={vt_plain['maximum_drawdown']} vol_targeted_dd={vt_scaled['maximum_drawdown']}")

    # Regime 5: Rising rate chop (idle cash yield 0 bps vs 400 bps in cash-heavy drawdown/downtrend)
    rate_steps = [(6 if i < 65 else (-18 if i < 200 else 12), 2_500_000) for i in range(320)]
    _, rate_ds, rate_sess = _build_single_bundle(workdir, 'rate_hike_chop', rate_steps, with_div=False)
    rate_0 = run_research(rate_ds, cfg, rate_sess[60], cash_yield_annual_bps=Decimal('0'))
    rate_400 = run_research(rate_ds, cfg, rate_sess[60], cash_yield_annual_bps=Decimal('400'))
    r0 = next(s for s in rate_0['scenarios'] if s['cost_multiplier'] == 2)
    r400 = next(s for s in rate_400['scenarios'] if s['cost_multiplier'] == 2)
    _check(assertions, 'cash_yield_earns_in_idle_cash_regime',
           r400['trend']['cash_yield_earned'] > 0
           and rate_400['cash_benchmark_return'] > 0
           and r400['trend']['total_return'] > r0['trend']['total_return'],
           f"ret_0={r0['trend']['total_return']} ret_400={r400['trend']['total_return']} earned={r400['trend']['cash_yield_earned']}")

    # Regime 6: Full-cycle chronological protocol + Walk-Forward + CPCV/PBO/DSR + Freeze + Single-Use Holdout
    rng_cyc = random.Random(1006)
    cyc_steps = (
        [(15 + rng_cyc.randint(-20, 26), 3_000_000) for _ in range(190)]
        + [(-22 + rng_cyc.randint(-25, 22), 3_500_000) for _ in range(140)]
        + [(24 + rng_cyc.randint(-20, 24), 3_200_000) for _ in range(60)]
        + [(-22 + rng_cyc.randint(-18, 16), 3_400_000) for _ in range(60)]
        + [(28 + rng_cyc.randint(-16, 22), 3_100_000) for _ in range(70)]
    )
    _, cyc_ds, cyc_sess = _build_single_bundle(workdir, 'full_cycle_protocol', cyc_steps)
    proto = parse_protocol({
        'schema_version': 1,
        'protocol_id': 'stress-full-cycle-v1',
        'development_start': cyc_sess[110].isoformat(),
        'development_end': cyc_sess[279].isoformat(),
        'validation_start': cyc_sess[285].isoformat(),
        'validation_end': cyc_sess[399].isoformat(),
        'holdout_start': cyc_sess[405].isoformat(),
        'holdout_end': cyc_sess[519].isoformat(),
        'embargo_sessions': 5,
        'candidate_lookbacks': [20, 50, 100],
        'selection_metric': 'validation_return_under_2x_cost',
    }, cyc_ds)

    reg_path = workdir / 'cycle_registry.sqlite'
    with ExperimentRegistry(reg_path) as reg:
        val_rep = evaluate_registered(cyc_ds, cfg, proto, code_id, registry=reg, run_id='cyc-val-1')
        wf_rep = walk_forward_diagnostics(
            cyc_ds, cfg, proto, code_id,
            train_min_sessions=160, step_sessions=40, block_size=15, bootstrap_samples=400, seed=20261006,
        )
        cpcv_rep = cpcv_evaluate(cyc_ds, cfg, proto, code_id, n_groups=6, k_test=2, purge_sessions=2)
        frozen = freeze_selection(cyc_ds, cfg, proto, code_id, val_rep)
        reg.register_freeze('cyc-val-1', frozen)
        hold_rep = release_holdout(frozen, cyc_ds, cfg, proto, code_id, registry=reg, run_id='cyc-hold-1')
        reuse_blocked = False
        try:
            release_holdout(frozen, cyc_ds, cfg, proto, code_id, registry=reg, run_id='cyc-hold-2')
        except InputError:
            reuse_blocked = True

    _check(assertions, 'cpcv_wf_and_single_use_holdout',
           cpcv_rep['split_count'] == 15 and wf_rep['fold_count'] >= 2 and reuse_blocked is True,
           f"cpcv_splits={cpcv_rep['split_count']}, wf_folds={wf_rep['fold_count']}, reuse_blocked={reuse_blocked}")

    # Recovery & Readiness E2E rehearsal on synthetic bars wrapped with declared Alpaca historical provenance
    rec_bundle, rec_ds, rec_sess = _build_single_bundle(
        workdir, 'recovery_hist_rehearsal', cyc_steps, kind='historical', alpaca_ref=True,
    )
    rec_cfg_path = workdir / 'rec_config.json'
    rec_proto_path = workdir / 'rec_proto.json'
    rec_out = workdir / 'rec_out'
    rec_out.mkdir(parents=True, exist_ok=True)
    atomic_replace(rec_cfg_path, canonical_json({
        'schema_version': 1, 'mode': 'simulation', 'symbol': 'SPY', 'initial_cash': '250000.00',
        'lookback': 50, 'target_fraction': '0.95', 'max_position_fraction': '0.98',
        'max_shares': 2000, 'max_order_notional': '300000.00', 'max_drawdown': '0.25',
        'participation_limit': '0.10',
        'costs': {
            'half_spread_bps': '1.0', 'slippage_bps': '2.0', 'impact_bps': '1.0',
            'commission_per_share': '0.005', 'minimum_commission': '1.00',
            'exchange_fee_bps': '0.2', 'sell_fee_bps': '0.3',
        },
    }))
    rec_cfg = parse_research_config(json.loads(rec_cfg_path.read_text(encoding='utf-8')))
    rec_proto_raw = {
        'schema_version': 1, 'protocol_id': 'rec-rehearsal-v1',
        'development_start': rec_sess[110].isoformat(), 'development_end': rec_sess[279].isoformat(),
        'validation_start': rec_sess[285].isoformat(), 'validation_end': rec_sess[399].isoformat(),
        'holdout_start': rec_sess[405].isoformat(), 'holdout_end': rec_sess[519].isoformat(),
        'embargo_sessions': 5, 'candidate_lookbacks': [20, 50, 100],
        'selection_metric': 'validation_return_under_2x_cost',
    }
    atomic_replace(rec_proto_path, canonical_json(rec_proto_raw))
    rec_proto = parse_protocol(rec_proto_raw, rec_ds)
    rec_reg_path = workdir / 'rec_registry.sqlite'
    with ExperimentRegistry(rec_reg_path) as rreg:
        rv = evaluate_registered(rec_ds, rec_cfg, rec_proto, code_id, registry=rreg, run_id='rec-val-1')
        rf = freeze_selection(rec_ds, rec_cfg, rec_proto, code_id, rv)
        rreg.register_freeze('rec-val-1', rf)
        rh = release_holdout(rf, rec_ds, rec_cfg, rec_proto, code_id, registry=rreg, run_id='rec-hold-1')
    # Simulate interrupted/missing report artifacts and restore purely from read-only SQLite evidence
    recovered_docs = recover_study(
        bundle=rec_bundle, config=rec_cfg_path, protocol=rec_proto_path,
        registry=rec_reg_path, output=rec_out, validation_run='rec-val-1', holdout_run='rec-hold-1',
    )
    readiness = verify_readiness(
        bundle=rec_bundle, config=rec_cfg_path, protocol=rec_proto_path,
        selection=rec_out / 'selection.json', holdout=rec_out / 'holdout.json',
        registry=rec_reg_path, require_alpaca_feed=True,
    )
    _check(assertions, 'study_recovery_and_readiness_verified',
           len(recovered_docs) == 3 and readiness['proceed_to_shadow'] is True and readiness['price_feed'] == 'iex',
           f"docs={len(recovered_docs)}, readiness={readiness['status']}, feed={readiness['price_feed']}")

    def _row_2x(res):
        s2 = next(s for s in res['scenarios'] if s['cost_multiplier'] == 2)
        return {
            'trend_return': str(s2['trend']['total_return']),
            'trend_drawdown': str(s2['trend']['maximum_drawdown']),
            'trend_trades': s2['trend']['trade_count'],
            'trend_rejections': s2['trend']['rejection_count'],
            'trend_halted': s2['trend']['halted'],
            'buy_hold_return': str(s2['buy_hold']['total_return']),
            'buy_hold_drawdown': str(s2['buy_hold']['maximum_drawdown']),
        }

    h2 = next(s['result'] for s in hold_rep['scenarios'] if s['cost_multiplier'] == 2)
    hb2 = next(s['result'] for s in hold_rep['benchmarks']['buy_hold'] if s['cost_multiplier'] == 2)
    return {
        'bull_expansion': {'baseline_2x': _row_2x(bull_base), 'adaptive_2x': _row_2x(bull_adap)},
        'bear_crisis': {'baseline_2x': _row_2x(bear_base), 'adaptive_2x': _row_2x(bear_adap)},
        'sideways_chop': {'baseline_2x': _row_2x(chop_base), 'adaptive_2x': _row_2x(chop_adap)},
        'vol_spike_flash': {'baseline_2x': _row_2x(flash_res), 'adaptive_2x': _row_2x(flash_adap)},
        'rate_hike_chop': {
            'zero_yield_2x': _row_2x(rate_0),
            'yield_400bps_2x': {
                **_row_2x(rate_400),
                'cash_yield_earned': str(r400['trend']['cash_yield_earned']),
                'cash_benchmark_return': str(rate_400['cash_benchmark_return']),
            },
        },
        'full_cycle_protocol': {
            'selected_lookback': frozen['selected_lookback'],
            'holdout_trend_return_2x': str(h2['total_return']),
            'holdout_trend_drawdown_2x': str(h2['maximum_drawdown']),
            'holdout_buy_hold_return_2x': str(hb2['total_return']),
            'holdout_buy_hold_drawdown_2x': str(hb2['maximum_drawdown']),
            'holdout_reuse_blocked': reuse_blocked,
            'walk_forward': {
                'fold_count': wf_rep['fold_count'],
                'combined_oos_trend_return': str(wf_rep['combined_oos_metrics']['trend']['total_return']),
                'combined_oos_trend_drawdown': str(wf_rep['combined_oos_metrics']['trend']['maximum_drawdown']),
                'combined_oos_buy_hold_return': str(wf_rep['combined_oos_metrics']['buy_hold']['total_return']),
                'paired_bootstrap_outperformance_p05': (
                    str(wf_rep['paired_block_resampling']['percentiles']['difference']['total_return']['p05'])
                    if wf_rep['paired_block_resampling'] else None
                ),
            },
            'cpcv': {
                'split_count': cpcv_rep['split_count'],
                'pbo': str(cpcv_rep['pbo']),
                'dsr': float(cpcv_rep['deflated_sharpe']['dsr']),
                'best_candidate_lookback': cpcv_rep['deflated_sharpe']['best_candidate_lookback'],
            },
        },
        'crash_recovery_readiness': {
            'recovered_file_count': len(recovered_docs),
            'proceed_to_shadow': readiness['proceed_to_shadow'],
            'outcome': readiness['outcome'],
            'price_feed': readiness['price_feed'],
        },
    }


def _build_universe(workdir, name, per_symbol_steps):
    intake_dirs = []
    start_prices = {'SPY': '450.00', 'TLT': '95.00', 'GLD': '220.00', 'SHV': '110.00'}
    for sym, steps in per_symbol_steps.items():
        sessions, bar_rows = _bars_from_daily_bps(date(2024, 1, 2), start_prices[sym], steps)
        div_idx = 80 if len(sessions) > 85 else 20
        divs = [(sessions[div_idx].isoformat(), '0.45', sessions[div_idx + 3].isoformat())]
        intake_dirs.append(_write_intake_dir(
            workdir / f'{name}_{sym}', symbol=sym, sessions=sessions, bar_rows=bar_rows, dividends=divs,
        ))
    out_zip = workdir / f'{name}_universe.mqdata'
    prepare_universe_bundle(intake_dirs, out_zip)
    return out_zip, read_universe_bundle(out_zip), sessions


def _run_multi_asset_suite(workdir, assertions):
    pcfg = parse_portfolio_config({
        'schema_version': 1,
        'mode': 'simulation',
        'symbols': ['SPY', 'TLT', 'GLD'],
        'defensive_symbol': 'SHV',
        'initial_cash': '300000.00',
        'lookback': 40,
        'vol_lookback': 20,
        'band_bps': 75,
        'confirm_days': 2,
        'cadence': 'weekly_end',
        'weighting': 'inverse_volatility',
        'target_gross_fraction': '0.96',
        'max_asset_fraction': '0.45',
        'max_shares_per_asset': 3000,
        'max_order_notional': '200000.00',
        'max_drawdown': '0.20',
        'participation_limit': '0.10',
        'rebalance_band_bps': 150,
        'settlement_days': 1,
        'cash_yield_annual_bps': '350',
        'costs': {
            'half_spread_bps': '1.0',
            'slippage_bps': '2.0',
            'impact_bps': '1.0',
            'commission_per_share': '0.005',
            'minimum_commission': '1.00',
            'exchange_fee_bps': '0.2',
            'sell_fee_bps': '0.3',
        },
    })

    def _make_steps(spy_fn, tlt_fn, gld_fn, n=240):
        return {
            'SPY': [(spy_fn(i), 4_000_000) for i in range(n)],
            'TLT': [(tlt_fn(i), 3_000_000) for i in range(n)],
            'GLD': [(gld_fn(i), 2_500_000) for i in range(n)],
            'SHV': [(2, 5_000_000) for _ in range(n)],
        }

    # 1. Negative correlation crisis: SPY crashes -36% while TLT & GLD rally
    neg_steps = _make_steps(
        lambda i: 14 if i < 75 else (-36 if i < 195 else 10),
        lambda i: 4 if i < 75 else (16 if i < 195 else 3),
        lambda i: 5 if i < 75 else (12 if i < 195 else 4),
    )
    _, neg_u, neg_s = _build_universe(workdir, 'neg_corr', neg_steps)
    neg_res = run_multi_asset_research(neg_u, pcfg, neg_s[55])
    neg2 = next(s for s in neg_res['scenarios'] if s['cost_multiplier'] == 2)
    _check(assertions, 'multi_asset_neg_corr_cushions_crisis',
           neg2['portfolio']['maximum_drawdown'] < neg2['benchmark_equal_hold']['maximum_drawdown']
           and neg2['portfolio']['total_return'] > neg2['benchmark_equal_hold']['total_return'],
           f"port={neg2['portfolio']['total_return']} eq={neg2['benchmark_equal_hold']['total_return']}")

    # 2. 2022-style simultaneous stock + bond selloff (SPY & TLT both sink; GLD chops; SHV saves NAV)
    dual_steps = _make_steps(
        lambda i: 12 if i < 70 else (-25 if i < 190 else 6),
        lambda i: 10 if i < 70 else (-27 if i < 190 else 4),
        lambda i: 6 if (i % 10) < 5 else -5,
    )
    _, dual_u, dual_s = _build_universe(workdir, 'dual_selloff', dual_steps)
    dual_res = run_multi_asset_research(dual_u, pcfg, dual_s[55])
    dual2 = next(s for s in dual_res['scenarios'] if s['cost_multiplier'] == 2)
    _check(assertions, 'multi_asset_2022_dual_selloff_defensive_exit',
           dual2['portfolio']['total_return'] > dual2['benchmark_equal_hold']['total_return'] + Decimal('0.08')
           and dual2['portfolio']['maximum_drawdown'] < dual2['benchmark_equal_hold']['maximum_drawdown'] - Decimal('0.08'),
           f"port_ret={dual2['portfolio']['total_return']} eq_ret={dual2['benchmark_equal_hold']['total_return']}")

    # 3. Rotation churn + T+1 proceeds + monotonic cost ladder
    rot_steps = _make_steps(
        lambda i: 28 if (i % 60) < 25 else -18,
        lambda i: 26 if ((i + 20) % 60) < 25 else -16,
        lambda i: 24 if ((i + 40) % 60) < 25 else -15,
    )
    _, rot_u, rot_s = _build_universe(workdir, 'rebalance_churn', rot_steps)
    rot_res = run_multi_asset_research(rot_u, pcfg, rot_s[55])
    r_by_mult = {s['cost_multiplier']: s['portfolio'] for s in rot_res['scenarios']}
    _check(assertions, 'multi_asset_t1_cost_ladder_and_rotations',
           r_by_mult[1]['trade_count'] >= 8 and r_by_mult[1]['fees_paid'] > 0
           and r_by_mult[1]['total_return'] > r_by_mult[2]['total_return'] > r_by_mult[5]['total_return']
           and r_by_mult[2]['cash_yield_earned'] > 0,
           f"trades={r_by_mult[1]['trade_count']} r1={r_by_mult[1]['total_return']} r2={r_by_mult[2]['total_return']} r5={r_by_mult[5]['total_return']}")

    def _pack(res_2x):
        return {
            'portfolio_return': str(res_2x['portfolio']['total_return']),
            'portfolio_drawdown': str(res_2x['portfolio']['maximum_drawdown']),
            'portfolio_trades': res_2x['portfolio']['trade_count'],
            'portfolio_cash_yield': str(res_2x['portfolio']['cash_yield_earned']),
            'eq_hold_return': str(res_2x['benchmark_equal_hold']['total_return']),
            'eq_hold_drawdown': str(res_2x['benchmark_equal_hold']['maximum_drawdown']),
        }

    return {
        'universe_symbols': ['SPY', 'TLT', 'GLD', 'SHV'],
        'neg_corr_crisis': _pack(neg2),
        'dual_stock_bond_selloff': _pack(dual2),
        'rebalance_churn_t1': {
            'cost_1x_return': str(r_by_mult[1]['total_return']),
            'cost_2x_return': str(r_by_mult[2]['total_return']),
            'cost_5x_return': str(r_by_mult[5]['total_return']),
            'trade_count': r_by_mult[1]['trade_count'],
            'fees_paid_2x': str(r_by_mult[2]['fees_paid']),
        },
    }


def _write_quote_tape(path, sessions, *, mode='causal_impulse', spread=Decimal('0.02')):
    base_mid = Decimal('500.00')
    half = (spread / Decimal(2)).quantize(CENT)
    rows = []
    seq = 0
    rng = random.Random(4242 if mode == 'noise' else 3131)
    for d_idx, sess in enumerate(sessions):
        day_base_ns = (1_790_000_000 + d_idx * 86_400) * 1_000_000_000
        ticks = 460
        for sec in range(ticks):
            sub_offsets_ms = (200, 750) if mode == 'causal_impulse' else (500,)
            for sub_ms in sub_offsets_ms:
                seq += 1
                ts_recv = day_base_ns + sec * 1_000_000_000 + sub_ms * 1_000_000
                ts_exch = ts_recv - 1_000_000
                if mode == 'causal_impulse':
                    phase = sec % 20
                    if phase == 0 and sub_ms == 750:
                        bid_sz, ask_sz, delta = 950, 200, Decimal('0.00')
                    elif phase == 1 and sub_ms == 200:
                        # Available to fast 10ms/100ms entries; missed by 500ms/1000ms delays
                        bid_sz, ask_sz, delta = 900, 200, Decimal('0.00')
                    elif phase == 1 and sub_ms == 750:
                        bid_sz, ask_sz, delta = 500, 200, Decimal('0.18')
                    elif 2 <= phase <= 12:
                        bid_sz, ask_sz, delta = 300, 300, Decimal('0.30')
                    elif 13 <= phase <= 15:
                        bid_sz, ask_sz, delta = 200, 600, Decimal('0.10')
                    else:
                        bid_sz, ask_sz, delta = 250, 250, Decimal('0.00')
                    mid = base_mid + delta
                elif mode == 'noise':
                    bid_sz = rng.choice((150, 250, 350, 500))
                    ask_sz = rng.choice((150, 250, 350, 500))
                    mid = base_mid + Decimal(rng.choice((-2, -1, 0, 1, 2))) * CENT
                else:  # wide_spread
                    phase = sec % 20
                    bid_sz, ask_sz = (800, 200) if phase == 0 else (250, 250)
                    delta = Decimal('0.05') if 1 <= phase <= 11 else Decimal('0.00')
                    mid = base_mid + delta
                bid = (mid - half).quantize(CENT)
                ask = (mid + half).quantize(CENT)
                rows.append([
                    sess, ts_exch, ts_recv, 'SPY', 'consolidated_sip_proxy', seq,
                    str(bid), str(ask), bid_sz, ask_sz, 'ok',
                ])
    with Path(path).open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f, lineterminator='\n')
        w.writerow(['session', 'ts_exchange_ns', 'ts_recv_ns', 'symbol', 'feed_scope',
                    'sequence', 'bid', 'ask', 'bid_size', 'ask_size', 'status'])
        w.writerows(rows)


def _run_microstructure_economics_evidence_suite(workdir, assertions):
    sessions = ('2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08')
    base_params = {
        'quantity': 100,
        'initial_settled_cash': Decimal('200000.00'),
        'cost_per_share_round_trip': Decimal('0.03'),
        'commission_per_order': Decimal('1.00'),
        'uncertainty_buffer_per_share': Decimal('0.02'),
        'max_participation': Decimal('0.50'),
        'l_entry_ns': 10_000_000,      # 10ms entry delay
        'l_response_ns': 25_000_000,   # 25ms ack delay
        'l_exit_ns': 10_000_000,       # 10ms exit delay
        'feed_delay_ns': 0,
        'max_quote_age_ns': 5 * ONE_SECOND_NS,
    }

    # 1. Predictable causal impulse tape -> selects model, opens sealed test, proves 12-cell latency decay
    causal_csv = workdir / 'causal_tape.csv'
    _write_quote_tape(causal_csv, sessions, mode='causal_impulse', spread=Decimal('0.02'))
    causal_ev, _ = load_quote_events(causal_csv)
    causal_rep = evaluate_six_models(
        causal_ev, dev_sessions=sessions[:2], val_sessions=(sessions[2],),
        test_sessions=(sessions[3],), base_policy_params=base_params,
        l2_penalty=1.0, open_sealed_test=True,
    )
    cells = {(c['exec_delay_ms'], c['feed_delay_ms']): c for c in causal_rep['latency_feed_sensitivity_12_cell']}
    fast_pnl = cells[(10, 0)]['net_pnl_before_recurring']
    slow_pnl = cells[(1000, 500)]['net_pnl_before_recurring']
    _check(assertions, 'microstructure_causal_selection_and_latency_decay',
           not causal_rep['family_rejected'] and causal_rep['selected_candidate'] is not None
           and causal_rep['sealed_test']['test_mean_daily_net'] > 0
           and len(cells) == 12 and fast_pnl > slow_pnl,
           f"sel={causal_rep['selected_candidate']} test_net={causal_rep['sealed_test']['test_mean_daily_net']} fast={fast_pnl} slow={slow_pnl}")

    # 2. Pure noise tape -> zero-edge family rejection
    noise_csv = workdir / 'noise_tape.csv'
    _write_quote_tape(noise_csv, sessions, mode='noise', spread=Decimal('0.02'))
    noise_ev, _ = load_quote_events(noise_csv)
    noise_rep = evaluate_six_models(
        noise_ev, dev_sessions=sessions[:2], val_sessions=(sessions[2],),
        test_sessions=(sessions[3],), base_policy_params=base_params,
        l2_penalty=1.0, open_sealed_test=True,
    )
    _check(assertions, 'microstructure_noise_family_rejected',
           noise_rep['family_rejected'] is True and noise_rep['selected_candidate'] is None
           and noise_rep['sealed_test'] is None,
           f"selected={noise_rep['selected_candidate']}")

    # 3. Wide-spread erosion tape ($0.14 spread vs $0.14 threshold)
    wide_csv = workdir / 'wide_tape.csv'
    _write_quote_tape(wide_csv, sessions, mode='wide_spread', spread=Decimal('0.14'))
    wide_ev, _ = load_quote_events(wide_csv)
    wide_params = {**base_params, 'cost_per_share_round_trip': Decimal('0.14')}
    wide_rep = evaluate_six_models(
        wide_ev, dev_sessions=sessions[:2], val_sessions=(sessions[2],),
        test_sessions=(sessions[3],), base_policy_params=wide_params,
        l2_penalty=1.0, open_sealed_test=True,
    )
    _check(assertions, 'microstructure_wide_spread_erodes_edge',
           wide_rep['family_rejected'] is True and wide_rep['selected_candidate'] is None,
           f"selected={wide_rep['selected_candidate']}")

    # 4. Alpaca JSONL quote intake with crossed quotes, zero prices, and ok quotes -> gap resilience
    jsonl_path = workdir / 'alpaca_quotes.jsonl'
    raw_lines = []
    t0 = datetime(2026, 10, 5, 13, 30, 0, tzinfo=timezone.utc)
    for k in range(30):
        ts = (t0 + timedelta(seconds=k)).isoformat().replace('+00:00', 'Z')
        if k == 10:
            rec = {'t': ts, 'bp': 500.05, 'ap': 500.00, 'bs': 100, 'as': 100}  # crossed -> gap
        elif k == 15:
            rec = {'t': ts, 'bp': 0, 'ap': 500.05, 'bs': 0, 'as': 100}      # zero bid -> gap
        elif k == 20:
            rec = {'t': ts, 'bp': 500.00, 'ap': 500.02, 'bs': 0, 'as': 0}      # zero size -> gap
        else:
            rec = {'t': ts, 'bp': 500.00, 'ap': 500.02, 'bs': 300, 'as': 300}
        raw_lines.append(json.dumps(rec))
    jsonl_path.write_text('\n'.join(raw_lines) + '\n', encoding='utf-8')
    converted_csv = workdir / 'converted_alpaca.csv'
    conv_meta = convert_alpaca_quotes(jsonl_path, converted_csv, symbol='SPY', feed='iex')
    conv_events, _ = load_quote_events(converted_csv)
    gap_count = sum(1 for e in conv_events if e.status == 'gap')
    grid_obs = build_grid_observations(
        conv_events, session='2026-10-05',
        grid_start_ns=conv_events[2].ts_recv_ns, grid_end_ns=conv_events[-1].ts_recv_ns,
        max_quote_age_ns=5 * ONE_SECOND_NS, feed_delay_ns=0,
    )
    _check(assertions, 'alpaca_jsonl_gap_resilience',
           conv_meta['rows'] == 30 and gap_count == 3 and len(grid_obs) >= 20,
           f"rows={conv_meta['rows']} gaps={gap_count} obs={len(grid_obs)}")

    # Economics (G0): account scaling $10k vs $25k vs $250k
    econ_common = {
        'schema_version': 1, 'evidence': 'synthetic', 'source_notes': 'stress benchmark',
        'instrument': 'SPY', 'currency': 'USD', 'reference_mid': '500.00',
        'cash_buffer': '1000.00', 'max_entry_notional': '125000.00',
        'quantities': [20, 100], 'round_trips_per_session': [5, 10],
        'scheduled_sessions': [d.isoformat() for d in _trading_days(date(2026, 10, 1), 22)],
        'calendar_notes': 'October weekday schedule', 'monthly_recurring_cost': '500.00',
        'startup_cost': '1000.00', 'movement_increment': '0.01',
        'buy_fee': {'per_share': '0.005', 'minimum': '1.00', 'cap_fraction': '0.01',
                    'external_per_order': '0', 'external_per_share': '0', 'external_fraction': '0'},
        'sell_fee': {'per_share': '0.005', 'minimum': '1.00', 'cap_fraction': '0.01',
                     'external_per_order': '0', 'external_per_share': '0.000145', 'external_fraction': '0.0000278'},
        'scenarios': [{'name': 'primary', 'entry_spread': '0.02', 'exit_spread': '0.02',
                       'entry_slippage': '0.01', 'exit_slippage': '0.01',
                       'entry_impact': '0.01', 'exit_impact': '0.01'}],
    }
    econ_reports = {
        label: assess_economics(parse_econ_config({**econ_common, 'settled_cash': cash_str}))
        for label, cash_str in (('small_10k', '10000.00'), ('mid_55k', '55000.00'), ('scaled_600k', '600000.00'))
    }
    small_100x10 = next(r for r in econ_reports['small_10k']['rows'] if r['quantity'] == 100 and r['round_trips_per_session'] == 10)
    scaled_100x10 = next(r for r in econ_reports['scaled_600k']['rows'] if r['quantity'] == 100 and r['round_trips_per_session'] == 10)
    scaled_20x5 = next(r for r in econ_reports['scaled_600k']['rows'] if r['quantity'] == 20 and r['round_trips_per_session'] == 5)
    _check(assertions, 'economics_account_scaling_g0',
           small_100x10['constraint_status'] == 'infeasible'
           and scaled_100x10['constraint_status'] == 'within_declared_bounds'
           and scaled_100x10['required_mid_move_bps'] < scaled_20x5['required_mid_move_bps'],
           f"small={small_100x10['constraint_failures']} scaled_status={scaled_100x10['constraint_status']} move_100={scaled_100x10['required_mid_move_bps']}bps vs move_20={scaled_20x5['required_mid_move_bps']}bps")

    # Evidence (G3): 30-day cohort verdicts (healthy vs stress loss vs incomplete unbounded outage)
    ev_dates = [d.isoformat() for d in _trading_days(date(2026, 9, 1), 30)]

    def _ev_payload(cid, primary_pnls, unbounded_idx=None, double_loss=False):
        def _rows(gross_fn, var_cost, rec_cost):
            out = []
            for idx, (s, gp) in enumerate(zip(ev_dates, primary_pnls)):
                is_unb = unbounded_idx == idx
                out.append({
                    'session': s,
                    'gross_pnl': None if is_unb else gross_fn(gp, idx),
                    'variable_cost': None if is_unb else var_cost,
                    'recurring_cost': None if is_unb else rec_cost,
                    'outcome_bounded': not is_unb,
                    'constraints_satisfied': True,
                    'quality_notes': 'synthetic outage' if is_unb else '',
                })
            return out

        return {
            'schema_version': 1, 'evidence_kind': 'synthetic', 'experiment_id': f'stress-{cid}',
            'candidate_id': cid, 'source_notes': 'synthetic cohort', 'cost_notes': 'declared fees',
            'scheduled_sessions': ev_dates,
            'scenarios': {
                'primary': _rows(lambda g, i: str(g), '15.00', '20.00'),
                'double_friction': _rows(lambda g, i: str(-10 if double_loss else g), '30.00', '20.00'),
                'tail_delay': _rows(lambda g, i: str(-15 if double_loss else g - 5), '22.00', '20.00'),
                'conservative_liquidity': _rows(lambda g, i: str(-12 if double_loss else g - 3), '20.00', '20.00'),
            },
        }

    ev_healthy = assess_evidence(parse_evidence_input(_ev_payload('healthy', [95 + (i % 5) * 8 for i in range(30)])))
    ev_reject = assess_evidence(parse_evidence_input(_ev_payload('stressed', [25 for _ in range(30)], double_loss=True)))
    ev_outage = assess_evidence(parse_evidence_input(_ev_payload('outage', [95 for _ in range(30)], unbounded_idx=12)))
    _check(assertions, 'evidence_30d_verdicts',
           ev_healthy['numeric_assessment'] == 'meets_pilot_numeric_criteria'
           and ev_reject['numeric_assessment'] == 'reject'
           and ev_outage['numeric_assessment'] == 'inconclusive',
           f"verdicts={(ev_healthy['numeric_assessment'], ev_reject['numeric_assessment'], ev_outage['numeric_assessment'])}")

    return {
        'microstructure': {
            'causal_flow': {
                'selected_candidate': causal_rep['selected_candidate'],
                'sealed_test_mean_daily_net': float(causal_rep['sealed_test']['test_mean_daily_net']),
                'cell_10ms_exec_0ms_feed_net': float(fast_pnl),
                'cell_1000ms_exec_500ms_feed_net': float(slow_pnl),
                'latency_matrix_cells': len(cells),
            },
            'pure_noise': {'family_rejected': noise_rep['family_rejected']},
            'wide_spread': {'family_rejected': wide_rep['family_rejected']},
            'alpaca_jsonl_gap_resilience': {
                'total_rows': conv_meta['rows'],
                'gap_rows': gap_count,
                'causal_observations': len(grid_obs),
            },
        },
        'economics_g0': {
            'small_10k_100x10_status': small_100x10['constraint_status'],
            'small_10k_100x10_failures': small_100x10['constraint_failures'],
            'scaled_600k_100x10_required_move_bps': str(scaled_100x10['required_mid_move_bps']),
            'scaled_600k_20x5_required_move_bps': str(scaled_20x5['required_mid_move_bps']),
        },
        'evidence_g3': {
            'healthy_verdict': ev_healthy['numeric_assessment'],
            'stressed_verdict': ev_reject['numeric_assessment'],
            'unbounded_outage_verdict': ev_outage['numeric_assessment'],
        },
    }


def _run_execution_control_session_broker_suite(workdir, assertions):
    # 1. Quant Execution: Almgren-Chriss urgency frontier + Implementation Shortfall
    ac_twap = almgren_chriss_schedule(
        total_shares=25000, horizon_seconds=1800, intervals=6,
        arrival_price=Decimal('500.00'), daily_volatility=Decimal('0.015'),
        adv_shares=4_000_000, temporary_impact_eta=Decimal('0.0002'),
        permanent_impact_gamma=Decimal('0.00004'), risk_aversion=Decimal('0'),
    )
    ac_urgent = almgren_chriss_schedule(
        total_shares=25000, horizon_seconds=1800, intervals=6,
        arrival_price=Decimal('500.00'), daily_volatility=Decimal('0.015'),
        adv_shares=4_000_000, temporary_impact_eta=Decimal('0.0002'),
        permanent_impact_gamma=Decimal('0.00004'), risk_aversion=Decimal('0.002'),
    )
    twap_slices = [r['shares'] for r in ac_twap['primary']['schedule']]
    urg_slices = [r['shares'] for r in ac_urgent['primary']['schedule']]
    is_partial = analyze_shortfall(
        side='BUY', arrival_price=Decimal('500.00'), decision_shares=1000,
        fills=[{'quantity': 400, 'price': '500.12', 'fees': '2.00'},
               {'quantity': 300, 'price': '500.28', 'fees': '1.50'}],
        benchmark_close=Decimal('501.40'),
    )
    _check(assertions, 'almgren_chriss_frontier_and_shortfall',
           sum(twap_slices) == 25000 and sum(urg_slices) == 25000
           and urg_slices[0] > twap_slices[0]
           and ac_urgent['primary']['shortfall_std_dollars'] < ac_twap['primary']['shortfall_std_dollars']
           and ac_urgent['primary']['expected_cost_dollars'] > ac_twap['primary']['expected_cost_dollars']
           and (is_partial['execution_slippage_dollars']
                + is_partial['opportunity_cost_dollars']
                + is_partial['explicit_fees_dollars']) == is_partial['total_implementation_shortfall_dollars'],
           f"twap0={twap_slices[0]} urg0={urg_slices[0]} std_twap={ac_twap['primary']['shortfall_std_dollars']} std_urg={ac_urgent['primary']['shortfall_std_dollars']}")

    # 2. Quant Control A: Pacing limit + cancel reserve + OTR breach + GTD expiry + market data disconnect
    ctrl_cfg_raw = {
        'schema_version': 1, 'mode': 'simulation', 'account': 'SIM', 'instrument': 'SPY', 'currency': 'USD',
        'initial_cash': '100000.00', 'initial_equity': '100000.00', 'session_start_equity': '100000.00',
        'initial_inventory': 0, 'max_units': 1000, 'max_order_notional': '60000.00',
        'max_position_notional': '90000.00', 'daily_loss_limit': '5000.00',
        'max_quote_age_ms': 5000, 'max_account_age_ms': 5000,
        'ack_timeout_ms': 2000, 'reconciliation_timeout_ms': 5000,
        'commission_per_share': '0.005', 'minimum_commission': '1.00',
        'exchange_fee_bps': '0', 'sell_fee_bps': '0',
        'outbound_rate_limit_per_sec': 4, 'cancel_reserve_count': 2, 'max_order_efficiency_ratio': '4.0',
    }
    ctrl_cfg = validate_control_config(ctrl_cfg_raw)

    def _ev(seq, t_ms, kind, payload):
        return {'sequence': seq, 'time_ms': t_ms, 'kind': kind, 'payload': payload}

    # Helper to bootstrap READY state
    def _ready_events(seq0=1, t0=1000):
        return [
            _ev(seq0, t0, 'begin_reconciliation', {}),
            _ev(seq0 + 1, t0 + 10, 'snapshot', {'generation': 1, 'component': 'positions', 'as_of': 0, 'complete': True,
                                                'data': {'account': 'SIM', 'instrument': 'SPY', 'quantity': 0}}),
            _ev(seq0 + 2, t0 + 20, 'snapshot', {'generation': 1, 'component': 'orders', 'as_of': 0, 'complete': True,
                                                'data': {'orders': []}}),
            _ev(seq0 + 3, t0 + 30, 'snapshot', {'generation': 1, 'component': 'executions', 'as_of': 0, 'complete': True,
                                                'data': {'executions': []}}),
            _ev(seq0 + 4, t0 + 40, 'snapshot', {'generation': 1, 'component': 'account', 'as_of': 0, 'complete': True,
                                                'data': {'account': 'SIM', 'currency': 'USD', 'cash': '100000.00', 'equity': '100000.00', 'received_ms': t0 + 40}}),
            _ev(seq0 + 5, t0 + 50, 'quote', {'bid': '499.90', 'ask': '500.00', 'received_ms': t0 + 50, 'data_type': 'realtime'}),
            _ev(seq0 + 6, t0 + 60, 'reset', {'generation': 1}),
        ]

    evs_a = _ready_events(1, 1000)
    seq = 8
    t = 2000
    # Submit 1: GTD order that expires via timer at t+600 -> emits GTD_EXPIRED cancel while reserving cash until cancelled
    evs_a.append(_ev(seq, t, 'intent', {'intent_id': 'gtd-1', 'instrument': 'SPY', 'side': 'BUY', 'quantity': 10,
                                        'limit_price': '500.00', 'created_ms': t, 'expires_ms': t + 5000, 'good_till_ms': t + 500}))
    seq += 1
    evs_a.append(_ev(seq, t + 100, 'ack', {'intent_id': 'gtd-1'})); seq += 1
    evs_a.append(_ev(seq, t + 550, 'timer', {})); seq += 1
    evs_a.append(_ev(seq, t + 600, 'cancelled', {'intent_id': 'gtd-1', 'broker_sequence': 1, 'filled_quantity': 0})); seq += 1

    # Submit 2+3+4 rapidly inside < 1000ms -> 3rd intent hits OUTBOUND_RATE_CAP (limit=4, cancel_reserve=2 -> cap=2)
    t_burst = 4_000
    evs_a.append(_ev(seq, t_burst, 'account', {'cash': '100000.00', 'equity': '100000.00', 'received_ms': t_burst, 'broker_sequence': 1})); seq += 1
    evs_a.append(_ev(seq, t_burst + 10, 'quote', {'bid': '499.90', 'ask': '500.00', 'received_ms': t_burst + 10, 'data_type': 'realtime'})); seq += 1
    for j in range(3):
        tid = f'pace-{j}'
        evs_a.append(_ev(seq, t_burst + 20 + j * 10, 'intent', {'intent_id': tid, 'instrument': 'SPY', 'side': 'BUY', 'quantity': 5,
                                                                 'limit_price': '500.00', 'created_ms': t_burst + 20 + j * 10,
                                                                 'expires_ms': t_burst + 5000})); seq += 1
    # Clean up pace-0 and pace-1 and rack up 10 actions vs 1 execution to trigger ORDER_EFFICIENCY_BREACH on otr-3
    evs_a.append(_ev(seq, t_burst + 100, 'ack', {'intent_id': 'pace-0'})); seq += 1
    evs_a.append(_ev(seq, t_burst + 110, 'ack', {'intent_id': 'pace-1'})); seq += 1
    evs_a.append(_ev(seq, t_burst + 120, 'fill', {'execution_id': 'ex-1', 'intent_id': 'pace-0', 'side': 'BUY',
                                                  'quantity': 5, 'price': '500.00', 'broker_sequence': 2, 'fees': '1.00'})); seq += 1
    evs_a.append(_ev(seq, t_burst + 150, 'cancel', {'intent_id': 'pace-1'})); seq += 1
    evs_a.append(_ev(seq, t_burst + 160, 'cancelled', {'intent_id': 'pace-1', 'broker_sequence': 3, 'filled_quantity': 0})); seq += 1

    # Next 3 submit+cancel pairs (actions 5..10), then otr-3 triggers ORDER_EFFICIENCY_BREACH
    cur_t = 5_500
    for k in range(4):
        evs_a.append(_ev(seq, cur_t, 'account', {'cash': '97499.00', 'equity': '99999.00', 'received_ms': cur_t, 'broker_sequence': 3 + k})); seq += 1
        evs_a.append(_ev(seq, cur_t + 10, 'quote', {'bid': '499.90', 'ask': '500.00', 'received_ms': cur_t + 10, 'data_type': 'realtime'})); seq += 1
        oid = f'otr-{k}'
        evs_a.append(_ev(seq, cur_t + 20, 'intent', {'intent_id': oid, 'instrument': 'SPY', 'side': 'BUY', 'quantity': 5,
                                                     'limit_price': '500.00', 'created_ms': cur_t + 20, 'expires_ms': cur_t + 5000})); seq += 1
        if k < 3:
            evs_a.append(_ev(seq, cur_t + 50, 'ack', {'intent_id': oid})); seq += 1
            evs_a.append(_ev(seq, cur_t + 60, 'cancel', {'intent_id': oid})); seq += 1
            evs_a.append(_ev(seq, cur_t + 70, 'cancelled', {'intent_id': oid, 'broker_sequence': 4 + k, 'filled_quantity': 0})); seq += 1
        cur_t += 1500
    evs_a.append(_ev(seq, cur_t, 'market_data_farm_disconnect', {})); seq += 1
    rep_a = replay_control(evs_a, ctrl_cfg)
    reasons_a = [o.get('reason') for o in rep_a.outputs]
    _check(assertions, 'control_gtd_pacing_otr_and_farm_disconnect',
           'GTD_EXPIRED' in reasons_a and 'OUTBOUND_RATE_CAP' in reasons_a
           and 'ORDER_EFFICIENCY_BREACH' in reasons_a and 'MARKET_DATA_FARM_DISCONNECTED' in rep_a.state.halt_reasons,
           f"reasons={reasons_a}, halts={rep_a.state.halt_reasons}")

    # Quant Control B: Durable Journal + Crash Restart -> UNKNOWN_OUTCOME -> Coherent 4-part Reconciliation -> READY
    journal_path = workdir / 'control_crash.journal.jsonl'
    base_evs = _ready_events(1, 1000)
    with OfflineRuntime(journal_path, ctrl_cfg) as rt:
        for ev in base_evs:
            rt.process(ev)
        rt.process(_ev(8, 1200, 'intent', {'intent_id': 'crash-1', 'instrument': 'SPY', 'side': 'BUY', 'quantity': 20,
                                            'limit_price': '500.00', 'created_ms': 1200, 'expires_ms': 5000}))
        rt.process(_ev(9, 1250, 'ack', {'intent_id': 'crash-1'}))
    # Restart while 'crash-1' is OPEN -> automatically enters RECONCILING with UNKNOWN_OUTCOME
    with OfflineRuntime(journal_path, ctrl_cfg, restart_time_ms=1400) as rt2:
        state_on_restart = rt2.state.mode
        restart_order_status = next(o.status for o in rt2.state.orders if o.intent.intent_id == 'crash-1')
        res_fail = rt2.process(_ev(11, 1410, 'reset', {'generation': rt2.state.generation}))
        premature_reason = res_fail.outputs[0]['reason']
        gen = rt2.state.generation
        # Supply coherent snapshots reconciling crash-1 as FILLED at $499.95, $1.00 fee -> cash = 100000 - 9999 - 1 = 90000.00
        rt2.process(_ev(12, 1450, 'snapshot', {'generation': gen, 'component': 'positions', 'as_of': 5, 'complete': True,
                                               'data': {'account': 'SIM', 'instrument': 'SPY', 'quantity': 20}}))
        rt2.process(_ev(13, 1460, 'snapshot', {'generation': gen, 'component': 'executions', 'as_of': 5, 'complete': True,
                                               'data': {'executions': [{'execution_id': 'cex-1', 'intent_id': 'crash-1', 'side': 'BUY',
                                                                        'quantity': 20, 'price': '499.95', 'broker_sequence': 5, 'fees': '1.00'}]}}))
        rt2.process(_ev(14, 1470, 'snapshot', {'generation': gen, 'component': 'orders', 'as_of': 5, 'complete': True,
                                               'data': {'orders': [{'intent_id': 'crash-1', 'side': 'BUY', 'quantity': 20,
                                                                    'limit_price': '500.00', 'filled_quantity': 20, 'remaining_quantity': 0, 'status': 'FILLED'}]}}))
        rt2.process(_ev(15, 1480, 'snapshot', {'generation': gen, 'component': 'account', 'as_of': 5, 'complete': True,
                                               'data': {'account': 'SIM', 'currency': 'USD', 'cash': '90000.00', 'equity': '99999.00', 'received_ms': 1480}}))
        rt2.process(_ev(16, 1490, 'quote', {'bid': '499.95', 'ask': '500.05', 'received_ms': 1490, 'data_type': 'realtime'}))
        rt2.process(_ev(17, 1500, 'reset', {'generation': gen}))
        recovered_mode, recovered_inv, recovered_cash = rt2.state.mode, rt2.state.inventory, rt2.state.cash

    _check(assertions, 'control_crash_restart_unknown_outcome_recovery',
           state_on_restart == 'RECONCILING' and restart_order_status == 'UNKNOWN_OUTCOME'
           and premature_reason == 'RECONCILIATION_REQUIRED'
           and recovered_mode == 'READY' and recovered_inv == 20 and recovered_cash == Decimal('90000.00'),
           f"restart={state_on_restart}, order_status={restart_order_status}, premature={premature_reason}, final=({recovered_mode}, inv={recovered_inv}, cash={recovered_cash})")

    # 3. Quant Session: Multi-day DecisionLedger crash/halt-latch across restarts + Slicing + MultiAssetLedger
    sess_steps = [(20, 4_000_000) for _ in range(70)]
    _, sess_ds, sess_days = _build_single_bundle(workdir, 'shadow_sess', sess_steps, start_day=date(2026, 7, 1))
    sess_cfg = _base_research_config(lookback=30, max_drawdown='0.15', initial_cash='200000.00')
    sched_raw = {
        'schema_version': 1, 'source': 'stress schedule',
        'sessions': [{'session': d.isoformat(), 'open_at': f'{d.isoformat()}T13:30:00+00:00',
                      'close_at': f'{d.isoformat()}T20:00:00+00:00'} for d in sess_days],
    }
    schedule = parse_schedule(sched_raw)
    ledger_db = workdir / 'shadow_ledger.sqlite'
    d1, d2, d3, d4 = sess_days[60], sess_days[61], sess_days[62], sess_days[63]

    def _snap(day, *, quote_age_s=10, cash='200000.00', nav='200000.00', peak='200000.00', shares=0, halted=False):
        now_s = f'{day.isoformat()}T14:00:00+00:00'
        q_dt = (datetime(day.year, day.month, day.day, 14, 0, tzinfo=timezone.utc) - timedelta(seconds=quote_age_s)).isoformat()
        return parse_snapshot({
            'schema_version': 1, 'mode': 'offline_shadow', 'account': 'SIM', 'symbol': 'SPY', 'currency': 'USD',
            'execution_session': day.isoformat(), 'now': now_s,
            'quote': {'bid': '510.00', 'ask': '510.10', 'as_of': q_dt, 'data_type': 'alpaca_iex_realtime'},
            'portfolio': {'cash': cash, 'settled_cash': cash, 'nav': nav, 'peak_nav': peak, 'shares': shares,
                          'as_of': now_s, 'reconciled': True, 'pending_orders': 0, 'uncertain_orders': 0, 'halted': halted},
            'policy': {'max_quote_age_seconds': 60, 'max_account_age_seconds': 60},
        })

    # Day 1: clean BUY proposal + direct handoff to Almgren-Chriss slicer
    rep1 = json.loads(DecisionLedger(ledger_db).plan(sess_ds, sess_cfg, schedule, _snap(d1)).decode('utf-8'))
    sliced_plan = slice_shadow_proposal(rep1['proposal'], daily_volume=4_000_000, intervals=6)
    # Day 2: -18% drawdown HALTED mark (valid mark latches entry_halted=True)
    rep2 = json.loads(DecisionLedger(ledger_db).plan(
        sess_ds, sess_cfg, schedule,
        _snap(d2, cash='164000.00', nav='164000.00', peak='200000.00', halted=True),
    ).decode('utf-8'))
    # Day 3: STALE_QUOTE invalid mark during halt -> preserves prior latched peak/entry_halted without corruption
    rep3 = json.loads(DecisionLedger(ledger_db).plan(
        sess_ds, sess_cfg, schedule,
        _snap(d3, quote_age_s=600, cash='199000.00', nav='199000.00', peak='200000.00', halted=False),
    ).decode('utf-8'))
    # Day 4: Fresh DecisionLedger object (simulating process restart!) with recovered NAV & halted=False -> latch holds!
    rep4 = json.loads(DecisionLedger(ledger_db).plan(
        sess_ds, sess_cfg, schedule,
        _snap(d4, quote_age_s=5, cash='199500.00', nav='199500.00', peak='200000.00', halted=False),
    ).decode('utf-8'))
    _check(assertions, 'session_halt_latch_across_stale_and_restart',
           rep1['status'] == 'PROPOSED' and rep1['proposal']['side'] == 'BUY'
           and sum(r['shares'] for r in sliced_plan['primary']['schedule']) == rep1['proposal']['quantity']
           and rep2['risk_memory']['entry_halted'] is True
           and rep3['risk_memory']['mark_valid'] is False and rep3['risk_memory']['entry_halted'] is True
           and rep4['status'] == 'BLOCKED' and 'DRAWDOWN_LIMIT' in rep4['blockers'],
           f"d1={rep1['status']} d3_valid={rep3['risk_memory']['mark_valid']} d4_blockers={rep4['blockers']}")

    # MultiAssetLedger shadow plan
    _, u_sess, u_days = _build_universe(workdir, 'ma_shadow', {
        s: [(20, 4_000_000) for _ in range(70)] for s in ('SPY', 'TLT', 'GLD', 'SHV')
    })
    ma_cfg = parse_portfolio_config({
        'schema_version': 1, 'mode': 'simulation', 'symbols': ['SPY', 'TLT', 'GLD'],
        'defensive_symbol': 'SHV', 'initial_cash': '250000.00', 'lookback': 30, 'vol_lookback': 15,
        'band_bps': 50, 'confirm_days': 2, 'cadence': 'daily', 'weighting': 'inverse_volatility',
        'target_gross_fraction': '0.96', 'max_asset_fraction': '0.45', 'max_shares_per_asset': 2000,
        'max_order_notional': '200000.00', 'max_drawdown': '0.20', 'participation_limit': '0.10',
        'rebalance_band_bps': 100, 'settlement_days': 1, 'cash_yield_annual_bps': '300',
        'costs': {'half_spread_bps': '1.0', 'slippage_bps': '2.0', 'impact_bps': '1.0',
                  'commission_per_share': '0.005', 'minimum_commission': '1.00',
                  'exchange_fee_bps': '0.2', 'sell_fee_bps': '0.3'},
    })
    ma_sched = parse_schedule({
        'schema_version': 1, 'source': 'ma schedule',
        'sessions': [{'session': d.isoformat(), 'open_at': f'{d.isoformat()}T13:30:00+00:00',
                      'close_at': f'{d.isoformat()}T20:00:00+00:00'} for d in u_days],
    })
    ma_day = u_days[60]
    ma_now = f'{ma_day.isoformat()}T14:00:00+00:00'
    ma_q_ts = f'{ma_day.isoformat()}T13:59:45+00:00'
    ma_snap = parse_portfolio_snapshot({
        'schema_version': 1, 'mode': 'offline_shadow', 'account': 'SIM', 'currency': 'USD',
        'execution_session': ma_day.isoformat(), 'now': ma_now,
        'quotes': {
            'SPY': {'bid': '490.00', 'ask': '490.10', 'as_of': ma_q_ts, 'data_type': 'alpaca_iex_realtime'},
            'TLT': {'bid': '102.00', 'ask': '102.05', 'as_of': ma_q_ts, 'data_type': 'alpaca_iex_realtime'},
            'GLD': {'bid': '235.00', 'ask': '235.10', 'as_of': ma_q_ts, 'data_type': 'alpaca_iex_realtime'},
            'SHV': {'bid': '110.00', 'ask': '110.01', 'as_of': ma_q_ts, 'data_type': 'alpaca_iex_realtime'},
        },
        'portfolio': {
            'cash': '250000.00', 'settled_cash': '250000.00', 'nav': '250000.00', 'peak_nav': '250000.00',
            'positions': {'SPY': 0, 'TLT': 0, 'GLD': 0, 'SHV': 0}, 'as_of': ma_now,
            'reconciled': True, 'pending_orders': 0, 'uncertain_orders': 0, 'halted': False,
        },
        'policy': {'max_quote_age_seconds': 60, 'max_account_age_seconds': 60},
    }, ma_cfg)
    ma_rep = json.loads(MultiAssetLedger(workdir / 'ma_ledger.sqlite').plan(u_sess, ma_cfg, ma_sched, ma_snap).decode('utf-8'))
    _check(assertions, 'multi_asset_shadow_ledger_proposed',
           ma_rep['status'] == 'PROPOSED' and len(ma_rep['proposals']) >= 2,
           f"status={ma_rep['status']}, proposals={len(ma_rep['proposals'])}")

    # 4. Quant Broker: ReadOnlyTransportProxy + run_paper_capture_session (FakeSDK) + Reconciliation Match/Mismatch
    class _FakeClient:
        def __init__(self, wrapper):
            self.w = wrapper
            self.connected = False
        def connect(self, h, p, cid): self.connected = True
        def serverVersion(self): return 176
        def run(self):
            self.w.nextValidId(101)
            self.w.managedAccounts('DU8877665')
        def reqPositions(self):
            c = type('C', (), {'conId': 756733, 'symbol': 'SPY', 'secType': 'STK', 'currency': 'USD', 'multiplier': '1'})()
            self.w.position('DU8877665', c, Decimal('100'), Decimal('500.00'))
            self.w.positionEnd()
        def cancelPositions(self): pass
        def reqAccountSummary(self, req_id, group, tags):
            vals = {'AccountType': 'INDIVIDUAL', 'NetLiquidation': '250000.00', 'TotalCashValue': '200000.00',
                    'SettledCash': '200000.00', 'AvailableFunds': '200000.00', 'ExcessLiquidity': '200000.00'}
            for tag, val in vals.items():
                self.w.accountSummary(req_id, 'DU8877665', tag, val, 'USD')
            self.w.accountSummaryEnd(req_id)
        def cancelAccountSummary(self, req_id): pass
        def reqAllOpenOrders(self): self.w.openOrderEnd()
        def reqExecutions(self, req_id, filt):
            c = type('C', (), {'conId': 756733, 'symbol': 'SPY', 'secType': 'STK', 'currency': 'USD', 'multiplier': '1'})()
            ex = type('E', (), {'acctNumber': 'DU8877665', 'execId': 'e-001', 'orderId': 10, 'permId': 999,
                                'clientId': 91, 'side': 'BOT', 'shares': '100', 'price': '500.00', 'time': '20261006 14:00:00 US/Eastern'})()
            cm = type('M', (), {'execId': 'e-001', 'commission': '1.00', 'currency': 'USD'})()
            self.w.execDetails(req_id, c, ex)
            self.w.commissionAndFeesReport(cm)
            self.w.execDetailsEnd(req_id)
        def disconnect(self): self.connected = False

    proxy_forbidden_blocked = False
    try:
        ReadOnlyTransportProxy(_FakeClient(None)).placeOrder(1, None, None)
    except InputError:
        proxy_forbidden_blocked = True

    class _FakeWrapper: pass
    class _FakeFilter: pass

    gw_cfg = validate_paper_target(host='127.0.0.1', port=4002, client_id=91, timeout=5.0,
                                   paper_confirmed=True, read_only_confirmed=True)
    paper_obs = run_paper_capture_session(gw_cfg, sdk=(_FakeWrapper, _FakeClient, _FakeFilter))
    raw_account_leaked = 'DU8877665' in canonical_json(paper_obs)

    class _NoopTransport:
        def connect(self, h, p, cid): pass
        def disconnect(self): pass
        def reqPositions(self): pass
        def cancelPositions(self): pass
        def reqAccountSummary(self, rid, g, t): pass
        def cancelAccountSummary(self, rid): pass
        def reqAllOpenOrders(self): pass
        def reqExecutions(self, rid, f): pass

    fixed_clk = lambda: datetime(2026, 10, 6, 14, 0, 0, tzinfo=timezone.utc)
    det_obs = run_capture_with_transport(
        _NoopTransport(),
        paper_confirmed=True, read_only_confirmed=True, clock=fixed_clk,
        driver=lambda col: (
            col.on_next_valid_id(101, server_version=176),
            col.on_managed_accounts('DU8877665'),
            col.on_position(account='DU8877665', con_id=756733, symbol='SPY', sec_type='STK', currency='USD', quantity='100', avg_cost='500.00'),
            col.on_position_end(),
            *[col.on_account_summary(req_id=col.summary_req_id, account='DU8877665', tag=tag,
                                     value=('INDIVIDUAL' if tag == 'AccountType' else ('250000.00' if tag == 'NetLiquidation' else '200000.00')),
                                     currency='USD') for tag in REQUIRED_SUMMARY_TAGS],
            col.on_account_summary_end(col.summary_req_id),
            col.on_open_order_end(),
            col.on_exec_details(req_id=col.exec_req_id, account='DU8877665', exec_id='e-001', order_id=10,
                                perm_id=999, client_id=91, con_id=756733, symbol='SPY', sec_type='STK',
                                currency='USD', side='BOT', shares='100', price='500.00', broker_time_raw='20261006 14:00:00 US/Eastern'),
            col.on_commission_and_fees_report(exec_id='e-001', commission='1.00', currency='USD'),
            col.on_exec_details_end(col.exec_req_id),
        ),
    )

    rec_match = reconcile_shadow_against_broker({'cash': '200000.00', 'settled_cash': '200000.00', 'shares': 100}, det_obs)
    rec_mismatch = reconcile_shadow_against_broker(
        {'cash': '195000.00', 'settled_cash': '195000.00', 'shares': 50},
        {**det_obs, 'open_orders': [{'order_id': 99}]},
    )
    mismatch_codes = [d['code'] for d in rec_mismatch['discrepancies']]

    _check(assertions, 'broker_readonly_redaction_and_reconciliation',
           proxy_forbidden_blocked is True
           and paper_obs['status'] == 'capture_complete'
           and paper_obs['orders_enabled'] is False
           and paper_obs['trading_readiness'] == 'blocked'
           and not raw_account_leaked
           and rec_match['matched'] is True
           and rec_mismatch['matched'] is False
           and {'UNEXPECTED_OPEN_ORDERS', 'CASH_MISMATCH', 'SETTLED_CASH_MISMATCH', 'POSITION_MISMATCH'}.issubset(mismatch_codes),
           f"status={paper_obs['status']} leaked={raw_account_leaked} mismatch={mismatch_codes}")

    # 5. End-to-End Closed-Loop Paper OMS Rehearsal (DecisionLedger -> AC -> OfflineRuntime crash drill -> T+1 -> Broker Reconcile)
    loop_steps = [(18 if i < 38 else (-95 if i < 48 else 65), 3_000_000) for i in range(65)]
    _, loop_ds, loop_days = _build_single_bundle(workdir, 'closed_loop_oms', loop_steps, start_day=date(2026, 5, 1), with_div=False)
    loop_cfg = _base_research_config(lookback=20, max_drawdown='0.35', initial_cash='100000.00')
    paper_loop_rep = run_closed_loop_paper_session(
        loop_ds, loop_cfg, start_session=loop_days[25], end_session=loop_days[60],
        workdir=workdir / 'closed_loop_work', crash_on_session=loop_days[25],
    )
    _check(assertions, 'closed_loop_paper_oms_zero_mismatch_with_crash_drill',
           paper_loop_rep['sessions_evaluated'] == 36
           and paper_loop_rep['reconciled_sessions'] == 36
           and paper_loop_rep['mismatch_count'] == 0
           and paper_loop_rep['crash_restart_reconciled'] is True
           and paper_loop_rep['executed_parent_orders'] >= 2
           and paper_loop_rep['orders_enabled'] is False
           and paper_loop_rep['execution_calibration'] is not None,
           f"reconciled={paper_loop_rep['reconciled_sessions']}/{paper_loop_rep['sessions_evaluated']}, orders={paper_loop_rep['executed_parent_orders']}")

    return {
        'execution': {
            'twap_slices': twap_slices,
            'urgent_slices': urg_slices,
            'twap_expected_cost_dollars': float(ac_twap['primary']['expected_cost_dollars']),
            'urgent_expected_cost_dollars': float(ac_urgent['primary']['expected_cost_dollars']),
            'twap_shortfall_std_dollars': float(ac_twap['primary']['shortfall_std_dollars']),
            'urgent_shortfall_std_dollars': float(ac_urgent['primary']['shortfall_std_dollars']),
            'partial_shortfall_bps': str(is_partial['total_implementation_shortfall_bps']),
        },
        'control': {
            'pacing_rejected_count': sum(1 for o in rep_a.outputs if o.get('reason') == 'OUTBOUND_RATE_CAP'),
            'otr_rejected_count': sum(1 for o in rep_a.outputs if o.get('reason') == 'ORDER_EFFICIENCY_BREACH'),
            'gtd_cancelled_count': sum(1 for o in rep_a.outputs if o.get('reason') == 'GTD_EXPIRED'),
            'farm_disconnect_halted': 'MARKET_DATA_FARM_DISCONNECTED' in rep_a.state.halt_reasons,
            'crash_restart_mode': state_on_restart,
            'premature_reset_blocked_reason': premature_reason,
            'recovered_mode': recovered_mode,
            'recovered_inventory': recovered_inv,
            'recovered_cash': str(recovered_cash),
        },
        'session': {
            'day1_status': rep1['status'],
            'day1_sliced_shares': sum(r['shares'] for r in sliced_plan['primary']['schedule']),
            'day2_entry_halted': rep2['risk_memory']['entry_halted'],
            'day3_stale_mark_valid': rep3['risk_memory']['mark_valid'],
            'day4_restart_blockers': rep4['blockers'],
            'multi_asset_proposal_count': len(ma_rep['proposals']),
        },
        'broker': {
            'forbidden_place_order_blocked': proxy_forbidden_blocked,
            'paper_capture_status': paper_obs['status'],
            'orders_enabled': paper_obs['orders_enabled'],
            'trading_readiness': paper_obs['trading_readiness'],
            'raw_account_id_leaked': raw_account_leaked,
            'reconcile_match': rec_match['matched'],
            'reconcile_mismatch_codes': mismatch_codes,
        },
        'closed_loop_paper_oms': {
            'sessions_evaluated': paper_loop_rep['sessions_evaluated'],
            'reconciled_sessions': paper_loop_rep['reconciled_sessions'],
            'mismatch_count': paper_loop_rep['mismatch_count'],
            'executed_parent_orders': paper_loop_rep['executed_parent_orders'],
            'executed_child_fills': paper_loop_rep['executed_child_fills'],
            'crash_restart_reconciled': paper_loop_rep['crash_restart_reconciled'],
            'calibrated_eta': str(paper_loop_rep['execution_calibration']['calibrated_temporary_impact_eta']),
        },
    }


def run_stress_suite():
    """Run every market-condition regime and fail-closed system stress test cleanly."""
    assertions = []
    with tempfile.TemporaryDirectory(prefix='quant_stress_') as tmp:
        workdir = Path(tmp)
        single = _run_single_asset_suite(workdir, assertions)
        multi = _run_multi_asset_suite(workdir, assertions)
        micro = _run_microstructure_economics_evidence_suite(workdir, assertions)
        exec_ctrl = _run_execution_control_session_broker_suite(workdir, assertions)

    identities = {pkg: source_identity(package=pkg)['source_sha256'] for pkg in PACKAGES}
    payload = {
        'schema_version': 1,
        'mode': 'offline_synthetic_market_stress_proof',
        'strategy_validation': 'unproven',
        'external_network_calls': 0,
        'live_orders_enabled': False,
        'code_identities': identities,
        'single_asset_regimes': single,
        'multi_asset_regimes': multi,
        'microstructure_economics_evidence': micro,
        'execution_control_session_broker': exec_ctrl,
        'assertions': assertions,
        'assertion_count': len(assertions),
        'passed_count': sum(1 for a in assertions if a['passed']),
        'all_assertions_passed': all(a['passed'] for a in assertions),
    }
    normalized = json.loads(canonical_json(payload))
    normalized['summary_sha256'] = hashlib.sha256(canonical_json(normalized).encode('utf-8')).hexdigest()
    return normalized


def render_markdown_proof(results):
    """Render concise verifiable Markdown proof report directly from computed JSON metrics."""
    sa = results['single_asset_regimes']
    ma = results['multi_asset_regimes']
    me = results['microstructure_economics_evidence']
    ec = results['execution_control_session_broker']

    def _pct(s, signed=True):
        val = float(s) * 100.0
        return f"{val:+.2f}%" if signed else f"{val:.2f}%"

    def _usd(s):
        return f"${float(s):,.2f}"

    lines = [
        '# Offline Synthetic Market-Condition Stress & Verification Proof',
        '',
        '> **Scope & Honest Disclosure (`AGENTS.md`):** Every regime and fault injection below uses deterministic **synthetic** data, zero external network calls (`external_network_calls: 0`), and `live_orders_enabled: false`. Summary percentages/dollars below are rounded to 2 decimal places from full-precision exact `Decimal` outputs stored in [`stress_results.json`](stress_results.json). These tests verify correctness, risk latches, cost accounting, fail-closed execution bounds, and overfitting firewalls in software; they **never** prove live trading profitability or production readiness.',
        '',
        f"- **Assertions passed:** `{results['passed_count']}/{results['assertion_count']}` (`all_assertions_passed: {results['all_assertions_passed']}`)",
        f"- **Canonical proof digest (`summary_sha256`):** `{results['summary_sha256']}`",
        f"- **Canonical JSON artifact:** [`stress_results.json`](stress_results.json)",
        '',
        '## 1. Single-Asset ETF Trend vs. Buy-and-Hold (`quant_research`, 2x Cost Multiplier)',
        '',
        '| Regime (Synthetic) | Baseline Return | Baseline Max DD | Adaptive Return | Adaptive Max DD | Buy & Hold Return | Buy & Hold Max DD | Notes |',
        '| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |',
    ]

    for key, label, note in (
        ('bull_expansion', 'Bull Expansion (320d)', 'Steady drift + quarterly dividends'),
        ('bear_crisis', 'Bear Crisis (320d)', 'Prolonged -42% drawdown + exit protection'),
        ('sideways_chop', 'Sideways Whipsaw Chop (320d)', 'Honest whipsaw loss in baseline vs overlay trade reduction'),
        ('vol_spike_flash', 'Flash Crash + Liquidity Drop (320d)', 'Volume drops to 12k shares; drawdown halts entries cleanly'),
    ):
        r = sa[key]
        b = r['baseline_2x']
        a = r['adaptive_2x']
        lines.append(
            f"| {label} | `{_pct(b['trend_return'])}` | `{_pct(b['trend_drawdown'], False)}` | `{_pct(a['trend_return'])}` | `{_pct(a['trend_drawdown'], False)}` | `{_pct(b['buy_hold_return'])}` | `{_pct(b['buy_hold_drawdown'], False)}` | {note} |"
        )

    rh = sa['rate_hike_chop']
    fc = sa['full_cycle_protocol']
    lines.extend([
        '',
        f"- **Rising-Rate Idle Cash Yield (`rate_hike_chop`, 2x cost):** 0 bps yield return `{_pct(rh['zero_yield_2x']['trend_return'])}` vs. 400 bps cash yield return `{_pct(rh['yield_400bps_2x']['trend_return'])}` (idle cash earned `{_usd(rh['yield_400bps_2x']['cash_yield_earned'])}`, cash benchmark `{_pct(rh['yield_400bps_2x']['cash_benchmark_return'])}`).",
        f"- **Full-Cycle Protocol & Overfitting Firewalls (`520d`):** Selected lookback `{fc['selected_lookback']}`, sealed holdout 2x return `{_pct(fc['holdout_trend_return_2x'])}` (DD `{_pct(fc['holdout_trend_drawdown_2x'], False)}`) vs. B&H `{_pct(fc['holdout_buy_hold_return_2x'])}` (DD `{_pct(fc['holdout_buy_hold_drawdown_2x'], False)}`), repeated holdout release blocked=`{fc['holdout_reuse_blocked']}`.",
        f"- **Walk-Forward (`{fc['walk_forward']['fold_count']}` folds):** Combined OOS trend return `{_pct(fc['walk_forward']['combined_oos_trend_return'])}` vs. B&H `{_pct(fc['walk_forward']['combined_oos_buy_hold_return'])}`; CPCV (`{fc['cpcv']['split_count']}` purged/embargoed splits) `PBO = {fc['cpcv']['pbo']}`, `DSR = {fc['cpcv']['dsr']:.6f}`.",
        f"- **Interrupted Study Recovery & Readiness:** Restored `{sa['crash_recovery_readiness']['recovered_file_count']}` immutable artifacts read-only from SQLite; readiness status `proceed_to_shadow={sa['crash_recovery_readiness']['proceed_to_shadow']}`, feed=`{sa['crash_recovery_readiness']['price_feed']}`.",
        '',
        '## 2. Multi-Asset Portfolio (`SPY`, `TLT`, `GLD`, `SHV`, Inverse-Vol, T+1 Settlement)',
        '',
        '| Regime (Synthetic 240d) | Portfolio Return (2x) | Portfolio Max DD | Equal-Hold Return | Equal-Hold Max DD | Trades | Cash Yield |',
        '| --- | ---: | ---: | ---: | ---: | ---: | ---: |',
        f"| Negative-Correlation Crisis | `{_pct(ma['neg_corr_crisis']['portfolio_return'])}` | `{_pct(ma['neg_corr_crisis']['portfolio_drawdown'], False)}` | `{_pct(ma['neg_corr_crisis']['eq_hold_return'])}` | `{_pct(ma['neg_corr_crisis']['eq_hold_drawdown'], False)}` | `{ma['neg_corr_crisis']['portfolio_trades']}` | `{_usd(ma['neg_corr_crisis']['portfolio_cash_yield'])}` |",
        f"| 2022-Style Stock+Bond Selloff | `{_pct(ma['dual_stock_bond_selloff']['portfolio_return'])}` | `{_pct(ma['dual_stock_bond_selloff']['portfolio_drawdown'], False)}` | `{_pct(ma['dual_stock_bond_selloff']['eq_hold_return'])}` | `{_pct(ma['dual_stock_bond_selloff']['eq_hold_drawdown'], False)}` | `{ma['dual_stock_bond_selloff']['portfolio_trades']}` | `{_usd(ma['dual_stock_bond_selloff']['portfolio_cash_yield'])}` |",
        '',
        f"- **Rotation Churn Cost Sensitivity (`rebalance_churn_t1`, `{ma['rebalance_churn_t1']['trade_count']}` trades):** 1x=`{_pct(ma['rebalance_churn_t1']['cost_1x_return'])}` > 2x=`{_pct(ma['rebalance_churn_t1']['cost_2x_return'])}` > 5x=`{_pct(ma['rebalance_churn_t1']['cost_5x_return'])}` (2x fees `{_usd(ma['rebalance_churn_t1']['fees_paid_2x'])}`).",
        '',
        '## 3. HFT Microstructure, Economics (G0), and Pilot Cohort Evidence (G3)',
        '',
        f"- **Causal Impulse Tape:** Selected `{me['microstructure']['causal_flow']['selected_candidate']}`; sealed test mean daily net `${me['microstructure']['causal_flow']['sealed_test_mean_daily_net']:.4f}`; 12-cell latency matrix degrades from `${me['microstructure']['causal_flow']['cell_10ms_exec_0ms_feed_net']:.4f}` (`10ms/0ms`) to `${me['microstructure']['causal_flow']['cell_1000ms_exec_500ms_feed_net']:.4f}` (`1000ms/500ms`).",
        f"- **Honest Family Rejections:** Pure-noise tape rejected (`family_rejected={me['microstructure']['pure_noise']['family_rejected']}`); wide `$0.14` spread erosion rejected (`family_rejected={me['microstructure']['wide_spread']['family_rejected']}`).",
        f"- **Alpaca JSONL Quote Intake & Gaps:** Parsed `{me['microstructure']['alpaca_jsonl_gap_resilience']['total_rows']}` JSONL quotes containing `{me['microstructure']['alpaca_jsonl_gap_resilience']['gap_rows']}` crossed/zero-quote gaps without hallucinated signals (`{me['microstructure']['alpaca_jsonl_gap_resilience']['causal_observations']}` causal observations).",
        f"- **G0 Account Scaling:** `$10k` account blocked as `{me['economics_g0']['small_10k_100x10_status']}` (`{me['economics_g0']['small_10k_100x10_failures']}`); `$600k` T+1 scaled account requires `{me['economics_g0']['scaled_600k_100x10_required_move_bps']}` bps break-even move at 100sh×10 vs `{me['economics_g0']['scaled_600k_20x5_required_move_bps']}` bps at 20sh×5.",
        f"- **G3 30-Day Cohorts:** Healthy=`{me['evidence_g3']['healthy_verdict']}`, Stress-Loss=`{me['evidence_g3']['stressed_verdict']}`, Outage (`outcome_bounded=false`)=`{me['evidence_g3']['unbounded_outage_verdict']}`.",
        '',
        '## 4. Execution Slicing, Fail-Closed Order Control, Shadow Risk-Memory, & Read-Only Broker Reconciliation',
        '',
        f"- **Almgren-Chriss Frontier (`25,000` shares):** TWAP slices=`{ec['execution']['twap_slices']}` (E[cost]=`${ec['execution']['twap_expected_cost_dollars']:.2f}`, std=`${ec['execution']['twap_shortfall_std_dollars']:.2f}`); Urgent (`lambda=0.002`) slices=`{ec['execution']['urgent_slices']}` (E[cost]=`${ec['execution']['urgent_expected_cost_dollars']:.2f}`, std=`${ec['execution']['urgent_shortfall_std_dollars']:.2f}`); partial shortfall=`{float(ec['execution']['partial_shortfall_bps']):.2f}` bps.",
        f"- **Order Control Faults:** GTD cancels=`{ec['control']['gtd_cancelled_count']}`, `OUTBOUND_RATE_CAP` rejections=`{ec['control']['pacing_rejected_count']}`, `ORDER_EFFICIENCY_BREACH` rejections=`{ec['control']['otr_rejected_count']}`, market-data disconnect halted=`{ec['control']['farm_disconnect_halted']}`.",
        f"- **Journal Crash Recovery:** Restart mode=`{ec['control']['crash_restart_mode']}` -> premature reset blocked (`{ec['control']['premature_reset_blocked_reason']}`) -> coherent 4-part snapshot recovers `{ec['control']['recovered_mode']}` (`inv={ec['control']['recovered_inventory']}`, cash=`${ec['control']['recovered_cash']}`).",
        f"- **Durable Shadow Risk-Memory:** Day-1 `{ec['session']['day1_status']}` sliced (`{ec['session']['day1_sliced_shares']}` shares) -> Day-2 drawdown latch (`entry_halted={ec['session']['day2_entry_halted']}`) -> Day-3 stale quote (`mark_valid={ec['session']['day3_stale_mark_valid']}`) preserves latch -> Day-4 process restart stays blocked (`{ec['session']['day4_restart_blockers']}`); Multi-Asset shadow ledger emitted `{ec['session']['multi_asset_proposal_count']}` proposals.",
        f"- **Read-Only Broker Capture & Reconciliation:** `placeOrder` blocked=`{ec['broker']['forbidden_place_order_blocked']}`, `paper_capture_status={ec['broker']['paper_capture_status']}`, `orders_enabled={ec['broker']['orders_enabled']}`, `trading_readiness={ec['broker']['trading_readiness']}`, raw account leaked=`{ec['broker']['raw_account_id_leaked']}`, matched=`{ec['broker']['reconcile_match']}`, mismatch detections=`{ec['broker']['reconcile_mismatch_codes']}`.",
        f"- **Closed-Loop Paper OMS Rehearsal:** `{ec['closed_loop_paper_oms']['reconciled_sessions']}/{ec['closed_loop_paper_oms']['sessions_evaluated']}` sessions reconciled with `$0.00` discrepancy (`mismatch_count={ec['closed_loop_paper_oms']['mismatch_count']}`), `{ec['closed_loop_paper_oms']['executed_parent_orders']}` parent orders / `{ec['closed_loop_paper_oms']['executed_child_fills']}` child fills, crash-restart recovered=`{ec['closed_loop_paper_oms']['crash_restart_reconciled']}`, empirical calibrated `eta_hat={ec['closed_loop_paper_oms']['calibrated_eta']}`.",
        '',
        '## 5. Assertion Ledger & Package Source Identities',
        '',
        '| Assertion | Status |',
        '| --- | --- |',
    ])
    for item in results['assertions']:
        lines.append(f"| `{item['name']}` | {'PASS' if item['passed'] else 'FAIL'} |")

    lines.extend(['', '### Verified Package Digests (`quant_core.serde.source_identity`)', ''])
    for pkg, sha in results['code_identities'].items():
        lines.append(f"- `{pkg}`: `{sha}`")
    lines.append('')
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-json', type=Path)
    parser.add_argument('--output-md', type=Path)
    parser.add_argument('--check', action='store_true',
                        help='Run all stress assertions and print compact summary.')
    args = parser.parse_args(argv)
    results = run_stress_suite()
    if args.output_json is not None:
        atomic_replace(args.output_json, canonical_json(results), mode=0o644)
    if args.output_md is not None:
        atomic_replace(args.output_md, render_markdown_proof(results), mode=0o644)
    summary = {
        'mode': results['mode'],
        'all_assertions_passed': results['all_assertions_passed'],
        'passed_count': results['passed_count'],
        'assertion_count': results['assertion_count'],
        'summary_sha256': results['summary_sha256'],
    }
    print(canonical_json(summary))
    return 0 if results['all_assertions_passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
