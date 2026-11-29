"""Strictly offline, read-only quantitative research, microstructure, execution,
and broker-readiness workbench tools for the local operator server.

Nothing here contacts any external API, reads credentials, or mutates shadow
ledgers/portfolios. Outputs normalize non-JSON Decimals/dates via canonical_json.
"""
from dataclasses import asdict, replace
from decimal import Decimal
import json
from pathlib import Path
import tempfile

from quant_broker import __main__ as broker_cli
from quant_broker.capture import ALLOWED_CLIENT_METHODS, FORBIDDEN_CLIENT_METHODS
from quant_broker.reconcile import reconcile_shadow_against_broker, run_capture_with_transport
from quant_control.domain import parse_event, validate_config as validate_control_config
from quant_control.runtime import replay as replay_control
from quant_core.serde import (InputError, canonical_json, decimal_value, read_json,
                              source_identity, strict_keys, whole)
from quant_data.bundle import prepare_universe_bundle, read_bundle, read_universe_bundle
from quant_economics.inputs import parse_config as parse_economics_config
from quant_economics.model import assess as assess_economics
from quant_evidence.assessment import assess as assess_evidence
from quant_evidence.inputs import parse_input as parse_evidence_input
from quant_execution.almgren_chriss import almgren_chriss_schedule, slice_shadow_proposal
from quant_local.preflight import assess as assess_preflight, collect as collect_preflight
from quant_microstructure.data import load_quote_events
from quant_microstructure.evaluate import evaluate_six_models
from quant_microstructure.features import ONE_SECOND_NS
from quant_research.backtest import run_research
from quant_research.config import parse_config as parse_research_config
from quant_research.data import load_dataset
from quant_research.evaluation import parse_protocol
from quant_research.portfolio import parse_portfolio_config, run_multi_asset_research
from quant_research.robustness import cpcv_evaluate, walk_forward_diagnostics
from quant_research.strategy import calendar_period_ends
from quant_session.paper_loop import run_closed_loop_paper_session

TOOLS = ('single_research', 'portfolio_research', 'economics', 'microstructure',
         'evidence', 'execution', 'paper_rehearse', 'readiness')


def list_local_artifacts(root):
    """Discover safe read-only bundles & quote tapes under examples/ and .research-output/."""
    root = Path(root).resolve()
    bundles, universes, tapes = [], [], []
    for base_name in ('examples', '.research-output'):
        base = root / base_name
        if not base.is_dir():
            continue
        for item in sorted(base.rglob('*')):
            if item.is_symlink() or not item.is_file():
                continue
            rel = item.relative_to(root).as_posix()
            if item.suffix == '.qdata':
                bundles.append(rel)
            elif item.suffix == '.mqdata':
                universes.append(rel)
            elif item.name == 'quote_tape.csv' or (base_name == '.research-output' and item.suffix == '.csv'):
                tapes.append(rel)
    return {'bundles': bundles[:50], 'universes': universes[:50], 'tapes': tapes[:50]}


def _safe_artifact_path(root, relpath, *, suffix):
    if not isinstance(relpath, str) or not relpath or relpath.startswith('/'):
        raise InputError('invalid local artifact relative path')
    root_resolved = Path(root).resolve()
    target = (root_resolved / relpath).resolve()
    if target.is_symlink() or not target.is_file() or target.suffix != suffix:
        raise InputError(f'missing or invalid artifact file ({suffix})')
    allowed_roots = (root_resolved / '.research-output', root_resolved / 'examples')
    if not any(target.is_relative_to(allowed) for allowed in allowed_roots):
        raise InputError('artifact path outside allowed workspace directories')
    return target


def _allowed_keys(params, allowed, name):
    if not isinstance(params, dict) or not set(params).issubset(allowed):
        raise InputError(f'{name}: unsupported fields')


def _json_safe(value):
    return json.loads(canonical_json(value))


def _bool_param(params, key, default):
    value = params.get(key, default)
    if type(value) is not bool:
        raise InputError(f'{key}: boolean required')
    return value


def _choice_param(params, key, allowed, default):
    value = params.get(key, default)
    if value not in allowed:
        raise InputError(f'{key}: expected one of {allowed}')
    return value


def _run_single_research(root, params):
    _allowed_keys(params, ('lookback', 'band_bps', 'confirm_days', 'cadence',
                           'cash_yield_annual_bps', 'target_vol_annual', 'bundle_relpath'),
                  'single_research params')
    cfg = parse_research_config(read_json(root / 'examples/research_config.json'))
    lookback = whole(params.get('lookback', cfg.lookback), 'lookback', minimum=2, maximum=250)
    band_bps = whole(params.get('band_bps', 0), 'band_bps', minimum=0, maximum=1000)
    confirm_days = whole(params.get('confirm_days', 1), 'confirm_days', minimum=1, maximum=20)
    cadence = _choice_param(params, 'cadence', ('daily', 'weekly_end', 'monthly_end'), 'daily')
    cash_yield = decimal_value(str(params.get('cash_yield_annual_bps', '0')), 'cash_yield_annual_bps')
    if cash_yield > Decimal('1500'):
        raise InputError('cash_yield_annual_bps exceeds 1500 bps cap')
    raw_tvol = params.get('target_vol_annual')
    target_vol = decimal_value(str(raw_tvol), 'target_vol_annual', positive=True) if raw_tvol not in (None, '') else None
    if target_vol is not None and target_vol > Decimal('2.0'):
        raise InputError('target_vol_annual exceeds 2.0 cap')

    rel = params.get('bundle_relpath')
    if rel:
        dataset = read_bundle(_safe_artifact_path(root, rel, suffix='.qdata'))
        proto_path = root / 'studies/spy-trend-v2/protocol.json'
        protocol_raw = read_json(proto_path) if proto_path.is_file() else read_json(root / 'examples/synthetic_protocol.json')
    else:
        dataset = load_dataset(root / 'examples/synthetic_spy_daily.csv',
                               root / 'examples/synthetic_spy_manifest.json')
        protocol_raw = read_json(root / 'examples/synthetic_protocol.json')

    if len(dataset.bars) <= lookback:
        raise InputError('dataset shorter than requested lookback')
    cfg = replace(cfg, lookback=lookback)
    sessions = [b.session for b in dataset.bars]
    period_ends = calendar_period_ends(sessions, cadence) if cadence != 'daily' else None
    eval_start = sessions[lookback]
    research = run_research(dataset, cfg, eval_start, band_bps=band_bps, confirm_days=confirm_days,
                            cadence=cadence, period_ends=period_ends, cash_yield_annual_bps=cash_yield,
                            target_vol_annual=target_vol)

    try:
        protocol = parse_protocol(protocol_raw, dataset)
    except InputError:
        n = len(sessions)
        cands = sorted({c for c in (20, 50, 100) if c < n // 4} | {min(lookback, max(2, n // 5))})
        w0 = max(cands) + 1
        d_end = max(w0 + 10, (n * 55) // 100)
        v_start = d_end + 6
        v_end = max(v_start + 10, (n * 78) // 100)
        h_start = v_end + 6
        h_end = n - 1
        if h_start >= h_end:
            raise
        protocol = parse_protocol({
            'schema_version': 1, 'protocol_id': 'workbench-dynamic',
            'development_start': sessions[w0].isoformat(), 'development_end': sessions[d_end].isoformat(),
            'validation_start': sessions[v_start].isoformat(), 'validation_end': sessions[v_end].isoformat(),
            'holdout_start': sessions[h_start].isoformat(), 'holdout_end': sessions[h_end].isoformat(),
            'embargo_sessions': 5, 'candidate_lookbacks': cands,
            'selection_metric': 'validation_return_under_2x_cost',
        }, dataset)
    code = source_identity()['source_sha256']
    step = max(20, (len(sessions) - lookback) // 12)
    walk_forward = walk_forward_diagnostics(
        dataset, cfg, protocol, code,
        train_min_sessions=max(40, len(sessions) // 8), step_sessions=step, block_size=10, bootstrap_samples=200,
    )
    cpcv = cpcv_evaluate(dataset, cfg, protocol, code, n_groups=5, k_test=2, purge_sessions=2)
    return {
        'tool': 'single_research',
        'source': rel or 'examples/synthetic_spy_daily.csv',
        'params': {'lookback': lookback, 'band_bps': band_bps, 'confirm_days': confirm_days,
                   'cadence': cadence, 'cash_yield_annual_bps': cash_yield},
        'research': research,
        'walk_forward': walk_forward,
        'cpcv': cpcv,
    }


def _run_portfolio_research(root, params):
    _allowed_keys(params, ('lookback', 'band_bps', 'confirm_days', 'cadence',
                           'weighting', 'rebalance_band_bps', 'cash_yield_annual_bps',
                           'universe_relpath'),
                  'portfolio_research params')
    raw = read_json(root / 'examples/multi_asset/portfolio_config.json')
    raw['lookback'] = whole(params.get('lookback', raw['lookback']), 'lookback', minimum=2, maximum=80)
    raw['band_bps'] = whole(params.get('band_bps', raw['band_bps']), 'band_bps', minimum=0, maximum=1000)
    raw['confirm_days'] = whole(params.get('confirm_days', raw['confirm_days']), 'confirm_days', minimum=1, maximum=20)
    raw['cadence'] = _choice_param(params, 'cadence', ('daily', 'weekly_end', 'monthly_end'), raw['cadence'])
    raw['weighting'] = _choice_param(params, 'weighting',
                                      ('equal_weight', 'inverse_volatility', 'risk_parity_corr'),
                                      raw['weighting'])
    raw['rebalance_band_bps'] = whole(params.get('rebalance_band_bps', raw['rebalance_band_bps']),
                                      'rebalance_band_bps', minimum=0, maximum=2000)
    cash_yield = decimal_value(str(params.get('cash_yield_annual_bps', raw['cash_yield_annual_bps'])),
                               'cash_yield_annual_bps')
    if cash_yield > Decimal('1500'):
        raise InputError('cash_yield_annual_bps exceeds 1500 bps cap')
    raw['cash_yield_annual_bps'] = format(cash_yield, 'f')

    pconfig = parse_portfolio_config(raw)
    rel = params.get('universe_relpath')
    if rel:
        universe = read_universe_bundle(_safe_artifact_path(root, rel, suffix='.mqdata'))
    else:
        multi_dir = root / 'examples/multi_asset'
        symbol_dirs = [multi_dir / sym for sym in (*pconfig.symbols, *(
            (pconfig.defensive_symbol,) if pconfig.defensive_symbol else ()))]
        with tempfile.TemporaryDirectory() as folder:
            bundle_path = Path(folder) / 'universe.mqdata'
            prepare_universe_bundle(symbol_dirs, bundle_path)
            universe = read_universe_bundle(bundle_path)
    warmup = max(pconfig.lookback, pconfig.vol_lookback)
    sessions = universe['sessions']
    if len(sessions) <= warmup:
        raise InputError('universe fixture has insufficient sessions for lookback')
    report = run_multi_asset_research(universe, pconfig, sessions[warmup])
    return {'tool': 'portfolio_research', 'source': rel or 'examples/multi_asset',
            'config': asdict(pconfig), 'report': report}


def _run_economics(root, params):
    _allowed_keys(params, ('settled_cash', 'monthly_recurring_cost', 'max_entry_notional', 'cash_buffer'),
                  'economics params')
    raw = read_json(root / 'examples/economics/synthetic.json')
    for key in ('settled_cash', 'monthly_recurring_cost', 'max_entry_notional', 'cash_buffer'):
        if key in params:
            val = decimal_value(str(params[key]), key)
            raw[key] = format(val, 'f')
    cfg = parse_economics_config(raw)
    return {'tool': 'economics', 'report': assess_economics(cfg)}


def _run_microstructure(root, params):
    _allowed_keys(params, ('l_entry_ms', 'feed_delay_ms', 'l2_penalty', 'open_sealed_test', 'tape_relpath'),
                  'microstructure params')
    raw = read_json(root / 'examples/microstructure/config.json')
    l_entry_ms = whole(params.get('l_entry_ms', raw['l_entry_ms']), 'l_entry_ms', minimum=0, maximum=5000)
    feed_delay_ms = whole(params.get('feed_delay_ms', raw['feed_delay_ms']), 'feed_delay_ms', minimum=0, maximum=5000)
    l2_penalty = float(decimal_value(str(params.get('l2_penalty', raw['l2_penalty'])), 'l2_penalty', positive=True))
    open_sealed = _bool_param(params, 'open_sealed_test', True)

    rel = params.get('tape_relpath')
    tape_path = _safe_artifact_path(root, rel, suffix='.csv') if rel else (root / 'examples/microstructure/quote_tape.csv')
    events, _ = load_quote_events(tape_path)
    policy_params = {
        'quantity': whole(raw['quantity'], 'quantity'),
        'initial_settled_cash': decimal_value(raw['initial_settled_cash'], 'initial_settled_cash', positive=True),
        'cost_per_share_round_trip': decimal_value(raw['cost_per_share_round_trip'], 'cost_per_share_round_trip'),
        'commission_per_order': decimal_value(raw['commission_per_order'], 'commission_per_order'),
        'uncertainty_buffer_per_share': decimal_value(raw['uncertainty_buffer_per_share'], 'uncertainty_buffer_per_share'),
        'max_participation': decimal_value(raw['max_participation'], 'max_participation', positive=True),
        'l_entry_ns': l_entry_ms * 1_000_000,
        'l_response_ns': whole(raw['l_response_ms'], 'l_response_ms', minimum=0) * 1_000_000,
        'l_exit_ns': whole(raw['l_exit_ms'], 'l_exit_ms', minimum=0) * 1_000_000,
        'feed_delay_ns': feed_delay_ms * 1_000_000,
        'max_quote_age_ns': 5 * ONE_SECOND_NS,
    }
    uniq_sessions = tuple(sorted({e.session for e in events}))
    if rel and (not set(raw['dev_sessions']).issubset(uniq_sessions)):
        if len(uniq_sessions) < 3:
            raise InputError('quote tape requires at least 3 distinct sessions')
        n_val = max(1, len(uniq_sessions) // 4)
        n_test = max(1, len(uniq_sessions) // 6)
        n_dev = len(uniq_sessions) - n_val - n_test
        if n_dev < 1:
            raise InputError('insufficient sessions to split dev/val/test')
        dev_s = uniq_sessions[:n_dev]
        val_s = uniq_sessions[n_dev:n_dev + n_val]
        test_s = uniq_sessions[n_dev + n_val:]
    else:
        dev_s = tuple(raw['dev_sessions'])
        val_s = tuple(raw['val_sessions'])
        test_s = tuple(raw['test_sessions'])
    report = evaluate_six_models(
        events,
        dev_sessions=dev_s,
        val_sessions=val_s,
        test_sessions=test_s,
        base_policy_params=policy_params,
        l2_penalty=l2_penalty,
        open_sealed_test=open_sealed,
    )
    return {
        'tool': 'microstructure',
        'source': rel or 'examples/microstructure/quote_tape.csv',
        'params': {'l_entry_ms': l_entry_ms, 'feed_delay_ms': feed_delay_ms,
                   'l2_penalty': l2_penalty, 'open_sealed_test': open_sealed},
        'report': report,
    }


def _run_evidence(root, params):
    _allowed_keys(params, (), 'evidence params')
    raw = read_json(root / 'examples/evidence/synthetic.json')
    parsed = parse_evidence_input(raw)
    return {'tool': 'evidence', 'report': assess_evidence(parsed)}


def _run_execution(root, params):
    _allowed_keys(params, ('total_shares', 'horizon_seconds', 'intervals', 'arrival_price',
                           'daily_volatility', 'adv_shares', 'temporary_impact_eta',
                           'permanent_impact_gamma', 'risk_aversion'),
                  'execution params')
    total_shares = whole(params.get('total_shares', 25000), 'total_shares', minimum=10, maximum=2_000_000)
    horizon_seconds = whole(params.get('horizon_seconds', 1800), 'horizon_seconds', minimum=60, maximum=23400)
    intervals = whole(params.get('intervals', 12), 'intervals', minimum=2, maximum=60)
    arrival_price = decimal_value(str(params.get('arrival_price', '500')), 'arrival_price', positive=True)
    daily_vol = decimal_value(str(params.get('daily_volatility', '0.015')), 'daily_volatility', positive=True)
    adv_shares = whole(params.get('adv_shares', 50_000_000), 'adv_shares', minimum=1000, maximum=10**11)
    eta = decimal_value(str(params.get('temporary_impact_eta', '0.0005')), 'temporary_impact_eta', positive=True)
    gamma = decimal_value(str(params.get('permanent_impact_gamma', '0.0001')), 'permanent_impact_gamma')
    lam = decimal_value(str(params.get('risk_aversion', '0.0002')), 'risk_aversion')
    if daily_vol > Decimal('0.5'):
        raise InputError('daily_volatility exceeds 50% bound')

    schedule = almgren_chriss_schedule(
        total_shares=total_shares, horizon_seconds=horizon_seconds, intervals=intervals,
        arrival_price=arrival_price, daily_volatility=daily_vol, adv_shares=adv_shares,
        temporary_impact_eta=eta, permanent_impact_gamma=gamma, risk_aversion=lam,
    )
    controls = []
    for path in sorted((root / 'examples/control').glob('A*.json')):
        raw = read_json(path)
        try:
            cfg = validate_control_config(raw['config'])
            events = tuple(parse_event(e) for e in raw['events'])
            res = replay_control(events, cfg)
            controls.append({
                'scenario_id': raw['scenario_id'],
                'status': res.state.mode,
                'orders': len(res.state.orders),
                'cash': res.state.cash,
                'inventory': res.state.inventory,
                'reasons': list(res.state.halt_reasons),
            })
        except InputError as error:
            controls.append({
                'scenario_id': raw.get('scenario_id', path.stem),
                'status': 'REJECTED',
                'orders': 0,
                'cash': None,
                'inventory': None,
                'reasons': [str(error)],
            })
    return {'tool': 'execution', 'schedule': schedule, 'controls': controls}


def _run_readiness(root, params):
    _allowed_keys(params, (), 'readiness params')
    client = broker_cli._SimulatedReadOnlyClient()
    capture = run_capture_with_transport(
        client, paper_confirmed=True, read_only_confirmed=True,
        driver=broker_cli._simulated_callbacks,
    )
    capture['transport_scope'] = 'offline_simulated_client'
    shadow_path = root / '.research-output/shadow/portfolio.json'
    if shadow_path.is_file():
        shadow_book = read_json(shadow_path)
        shadow_source = 'declared_shadow_book'
    else:
        shadow_book = {'cash': '50000', 'settled_cash': '50000', 'shares': 0}
        shadow_source = 'reference_50k_flat'
    reconcile = reconcile_shadow_against_broker(shadow_book, capture)
    preflight = assess_preflight(collect_preflight(skip_cuda=True))
    return {
        'tool': 'readiness',
        'broker_capture': capture,
        'shadow_reconciliation': {'source': shadow_source, **reconcile},
        'client_calls': [list(call) for call in client.calls],
        'allowed_methods': sorted(ALLOWED_CLIENT_METHODS),
        'forbidden_methods': sorted(FORBIDDEN_CLIENT_METHODS),
        'preflight': preflight,
    }


def _run_paper_rehearse(root, params):
    _allowed_keys(params, ('bundle_relpath', 'lookback', 'session_count', 'drill_crash'), 'paper_rehearse params')
    cfg = parse_research_config(read_json(root / 'examples/research_config.json'))
    lookback = whole(params.get('lookback', min(50, cfg.lookback)), 'lookback', minimum=2, maximum=120)
    session_count = whole(params.get('session_count', 15), 'session_count', minimum=5, maximum=45)
    drill_crash = _bool_param(params, 'drill_crash', True)
    rel = params.get('bundle_relpath')
    if rel:
        dataset = read_bundle(_safe_artifact_path(root, rel, suffix='.qdata'))
    else:
        dataset = load_dataset(root / 'examples/synthetic_spy_daily.csv',
                               root / 'examples/synthetic_spy_manifest.json')
    if len(dataset.bars) <= lookback + session_count:
        raise InputError('insufficient bars for closed-loop paper rehearsal window')
    cfg = replace(cfg, lookback=lookback, initial_cash=Decimal('100000.00'), max_order_notional=Decimal('100000.00'))
    start_idx = max(lookback, len(dataset.bars) - session_count)
    start_day = dataset.bars[start_idx].session
    end_day = dataset.bars[-1].session
    crash_day = dataset.bars[min(len(dataset.bars) - 2, start_idx + 2)].session if drill_crash else None
    with tempfile.TemporaryDirectory(prefix='paper_wb_') as folder:
        report = run_closed_loop_paper_session(
            dataset, cfg, start_session=start_day, end_session=end_day,
            workdir=Path(folder), crash_on_session=crash_day,
        )
    return {'tool': 'paper_rehearse', 'source': rel or 'examples/synthetic_spy_daily.csv', 'report': report}


RUNNERS = {
    'single_research': _run_single_research,
    'portfolio_research': _run_portfolio_research,
    'economics': _run_economics,
    'microstructure': _run_microstructure,
    'evidence': _run_evidence,
    'execution': _run_execution,
    'paper_rehearse': _run_paper_rehearse,
    'readiness': _run_readiness,
}


def run_workbench(root, payload):
    """Execute one bounded, offline, read-only workbench analytical tool."""
    strict_keys(payload, ('tool', 'params'), 'workbench request')
    tool = payload['tool']
    if not isinstance(tool, str) or tool not in RUNNERS:
        raise InputError(f'unknown workbench tool: {tool!r}')
    params = payload['params']
    if not isinstance(params, dict) or len(params) > 32:
        raise InputError('workbench params must be a bounded JSON object')
    return _json_safe(RUNNERS[tool](Path(root).resolve(), params))
