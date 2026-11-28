"""Multi-asset offline shadow session planner and durable SQLite ledger."""

from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3

from quant_core.serde import (InputError, _pairs, canonical_json, decimal_value,
                              fixed_decimal, iso_date, strict_keys, whole)
from quant_research.portfolio import PortfolioConfig, parse_portfolio_config
from quant_research.risk import DrawdownState
from quant_research.strategy import (TrendSignal, adaptive_trend_signals,
                                     calendar_period_ends, trailing_volatility)
from .inputs import timestamp

MAX_QUOTE_TYPES = ('synthetic', 'alpaca_iex_realtime')


def decision_digest(report):
    return hashlib.sha256(canonical_json({key: value for key, value in report.items()
                                          if key != 'decision_id'}).encode()).hexdigest()


def parse_portfolio_snapshot(raw, config):
    if not isinstance(config, PortfolioConfig):
        raise InputError('parsed PortfolioConfig required')
    strict_keys(raw, ('schema_version', 'mode', 'account', 'currency', 'execution_session',
                      'now', 'quotes', 'portfolio', 'policy'), 'portfolio snapshot')
    if type(raw['schema_version']) is not int or raw['schema_version'] != 1:
        raise InputError('unsupported portfolio snapshot schema')
    if (raw['mode'], raw['account'], raw['currency']) != ('offline_shadow', 'SIM', 'USD'):
        raise InputError('only offline_shadow SIM/USD supported')

    all_symbols = tuple(config.symbols) + ((config.defensive_symbol,) if config.defensive_symbol else ())
    quotes_raw = raw['quotes']
    if not isinstance(quotes_raw, dict) or set(quotes_raw) != set(all_symbols):
        raise InputError('quotes must cover every symbol in PortfolioConfig exactly')
    quotes = {}
    for sym, q in quotes_raw.items():
        strict_keys(q, ('bid', 'ask', 'as_of', 'data_type'), f'quote[{sym}]')
        if q['data_type'] not in MAX_QUOTE_TYPES:
            raise InputError(f'unsupported quote data_type for {sym}')
        bid = decimal_value(q['bid'], f'quote[{sym}].bid', positive=True)
        ask = decimal_value(q['ask'], f'quote[{sym}].ask', positive=True)
        if bid > ask:
            raise InputError(f'crossed quote for {sym}')
        quotes[sym] = {'bid': bid, 'ask': ask,
                       'as_of': timestamp(q['as_of'], f'quote[{sym}].as_of'),
                       'data_type': q['data_type']}

    port = raw['portfolio']
    strict_keys(port, ('cash', 'settled_cash', 'nav', 'peak_nav', 'positions', 'as_of',
                       'reconciled', 'pending_orders', 'uncertain_orders', 'halted'), 'portfolio')
    parsed_port = {key: decimal_value(port[key], key, positive=key in ('nav', 'peak_nav'))
                   for key in ('cash', 'settled_cash', 'nav', 'peak_nav')}
    if parsed_port['settled_cash'] > parsed_port['cash'] or parsed_port['peak_nav'] < parsed_port['nav']:
        raise InputError('invalid settled cash or peak NAV')
    pos_raw = port['positions']
    if not isinstance(pos_raw, dict) or set(pos_raw) != set(all_symbols):
        raise InputError('portfolio.positions must cover every PortfolioConfig symbol')
    parsed_port['positions'] = {sym: whole(pos_raw[sym], f'positions[{sym}]', minimum=0)
                                for sym in all_symbols}
    for key in ('pending_orders', 'uncertain_orders'):
        parsed_port[key] = whole(port[key], key, minimum=0)
    for key in ('reconciled', 'halted'):
        if type(port[key]) is not bool:
            raise InputError(f'{key}: strict boolean required')
        parsed_port[key] = port[key]
    parsed_port['as_of'] = timestamp(port['as_of'], 'portfolio.as_of')
    strict_keys(raw['policy'], ('max_quote_age_seconds', 'max_account_age_seconds'), 'policy')
    return {
        'mode': raw['mode'],
        'account': raw['account'],
        'currency': raw['currency'],
        'execution_session': iso_date(raw['execution_session'], 'execution_session'),
        'now': timestamp(raw['now'], 'now'),
        'quotes': quotes,
        'portfolio': parsed_port,
        'policy': {key: whole(value, key) for key, value in raw['policy'].items()},
    }


@fixed_decimal
def plan_portfolio_session(universe, config, schedule, snapshot, source_hashes=None, risk_memory=None):
    """Causal multi-asset portfolio shadow planning with latched drawdown risk memory."""
    if not isinstance(config, PortfolioConfig):
        raise InputError('parsed PortfolioConfig required')
    datasets = universe['datasets']
    all_symbols = tuple(config.symbols) + ((config.defensive_symbol,) if config.defensive_symbol else ())
    if not set(all_symbols).issubset(datasets):
        raise InputError('universe bundle missing configured symbols')

    now = snapshot['now']
    port = snapshot['portfolio']
    quotes = snapshot['quotes']
    policy = snapshot['policy']
    mtm_holdings = sum((port['positions'][sym] * quotes[sym]['bid'] for sym in all_symbols), Decimal(0))
    effective_nav = min(port['nav'], port['cash'] + mtm_holdings)
    prev_risk = risk_memory or {'peak_nav': Decimal(0), 'maximum_drawdown': Decimal(0),
                                'entry_halted': False, 'previous_session': None}
    peak = max(port['peak_nav'], prev_risk['peak_nav'], effective_nav)
    drawdown = (peak - effective_nav) / peak if peak > 0 else Decimal(0)

    input_digest = hashlib.sha256(canonical_json({
        'config': asdict(config), 'schedule': schedule, 'snapshot': snapshot,
    }).encode()).hexdigest()

    report = {
        'schema_version': 1,
        'mode': 'offline_multi_asset_shadow',
        'account': 'SIM',
        'symbols': list(all_symbols),
        'currency': 'USD',
        'strategy_validation': 'unproven',
        'execution_session': snapshot['execution_session'],
        'signal_session': None,
        'signals': {},
        'target_weights': {},
        'status': 'BLOCKED',
        'proposals': [],
        'blockers': [],
        'consumed_causal_bars': 0,
        'declared_nav': port['nav'],
        'effective_nav': effective_nav,
        'drawdown': drawdown,
        'source_hashes': {'universe': universe['metadata'].get('universe_sha256'), **(source_hashes or {})},
        'decision_inputs_sha256': input_digest,
    }
    blockers = report['blockers']
    sessions = schedule['sessions']
    exec_idx = next((i for i, item in enumerate(sessions)
                     if item['session'] == snapshot['execution_session']), None)
    causal_by_sym = {}
    if exec_idx is None:
        blockers.append('MISSING_EXECUTION_SESSION')
    else:
        exec_win = sessions[exec_idx]
        if not exec_win['open_at'] <= now < exec_win['close_at']:
            blockers.append('OUTSIDE_EXECUTION_WINDOW')
        for sym in all_symbols:
            if quotes[sym]['as_of'] < exec_win['open_at']:
                blockers.append(f'QUOTE_BEFORE_OPEN:{sym}')
        if exec_idx == 0:
            blockers.append('MISSING_SIGNAL_SESSION')
        else:
            previous = sessions[exec_idx - 1]
            report['signal_session'] = previous['session']
            if previous['close_at'] > now:
                blockers.append('SIGNAL_NOT_COMPLETED')
            ref_bars = tuple(b for b in datasets[config.symbols[0]].bars if b.session <= previous['session'])
            report['consumed_causal_bars'] = len(ref_bars)
            expected = tuple(item['session'] for item in sessions[:exec_idx]
                             if ref_bars and item['session'] >= ref_bars[0].session)
            if not ref_bars or tuple(b.session for b in ref_bars) != expected or ref_bars[-1].session != previous['session']:
                blockers.append('CAUSAL_COVERAGE')
            else:
                warmup = max(config.lookback, config.vol_lookback)
                if len(ref_bars) < warmup + 1:
                    blockers.append('WARMUP')
                else:
                    sig_sessions = [b.session for b in ref_bars]
                    p_ends = calendar_period_ends(sig_sessions, config.cadence) if config.cadence != 'daily' else None
                    for sym in all_symbols:
                        bars = tuple(b for b in datasets[sym].bars if b.session <= previous['session'])
                        causal_by_sym[sym] = bars
                    sigs = {}
                    vols = {}
                    for sym in config.symbols:
                        s_list = adaptive_trend_signals(
                            causal_by_sym[sym], config.lookback, band_bps=config.band_bps,
                            confirm_days=config.confirm_days, cadence=config.cadence, period_ends=p_ends,
                        )
                        sigs[sym] = s_list[-1]
                        report['signals'][sym] = s_list[-1].value
                        vols[sym] = trailing_volatility(causal_by_sym[sym], config.vol_lookback)[-1]
                    active = [sym for sym in config.symbols if sigs[sym] == TrendSignal.LONG]
                    weights = {sym: Decimal(0) for sym in all_symbols}
                    if active:
                        if config.weighting == 'equal_weight':
                            raw_w = {sym: Decimal(1) / Decimal(len(config.symbols)) for sym in active}
                        else:
                            inv = {sym: (Decimal(1) / vols[sym] if vols[sym] is not None and vols[sym] > 0 else Decimal(1))
                                   for sym in active}
                            denom = sum(inv.values(), Decimal(0))
                            raw_w = {sym: (inv[sym] / denom) if denom > 0 else Decimal(0) for sym in active}
                        allocated = Decimal(0)
                        for sym in active:
                            w = min(config.target_gross_fraction * raw_w[sym], config.max_asset_fraction)
                            weights[sym] = w
                            allocated += w
                        if config.defensive_symbol is not None:
                            weights[config.defensive_symbol] = max(Decimal(0), config.target_gross_fraction - allocated)
                    elif config.defensive_symbol is not None:
                        weights[config.defensive_symbol] = config.target_gross_fraction
                    report['target_weights'] = weights

    for sym in all_symbols:
        age = (now - quotes[sym]['as_of']).total_seconds()
        if age < 0:
            blockers.append(f'FUTURE_QUOTE:{sym}')
        elif age > policy['max_quote_age_seconds']:
            blockers.append(f'STALE_QUOTE:{sym}')
    acc_age = (now - port['as_of']).total_seconds()
    if acc_age < 0:
        blockers.append('FUTURE_ACCOUNT')
    elif acc_age > policy['max_account_age_seconds']:
        blockers.append('STALE_ACCOUNT')
    for cond, reason in ((not port['reconciled'], 'UNRECONCILED'),
                         (port['pending_orders'] > 0, 'PENDING_ORDERS'),
                         (port['uncertain_orders'] > 0, 'UNCERTAIN_ORDERS'),
                         (port['halted'], 'HALTED'),
                         (effective_nav == 0, 'ZERO_EFFECTIVE_NAV')):
        if cond:
            blockers.append(reason)

    invalid_prefixes = ('STALE_', 'FUTURE_', 'UNRECONCILED', 'PENDING_ORDERS', 'UNCERTAIN_ORDERS',
                        'ZERO_EFFECTIVE_NAV', 'OUTSIDE_EXECUTION_WINDOW', 'QUOTE_BEFORE_OPEN', 'MISSING_EXECUTION_SESSION')
    mark_valid = not any(any(b.startswith(p) for p in invalid_prefixes) for b in blockers)
    maximum_drawdown = prev_risk['maximum_drawdown']
    entry_halted = prev_risk['entry_halted']
    if mark_valid:
        maximum_drawdown = max(maximum_drawdown, drawdown)
        entry_halted = entry_halted or maximum_drawdown >= config.max_drawdown
    report['risk_memory'] = {
        'peak_nav': peak if mark_valid else prev_risk['peak_nav'],
        'maximum_drawdown': maximum_drawdown,
        'entry_halted': entry_halted,
        'mark_valid': mark_valid,
        'previous_session': prev_risk['previous_session'],
    }

    if not blockers:
        band = Decimal(config.rebalance_band_bps) / Decimal(10000)
        settled_avail = port['settled_cash']
        for sym in all_symbols:
            cur_shares = port['positions'][sym]
            tgt_w = report['target_weights'].get(sym, Decimal(0))
            bid = quotes[sym]['bid']
            ask = quotes[sym]['ask']
            cur_w = (Decimal(cur_shares) * bid / effective_nav) if effective_nav > 0 else Decimal(0)
            prev_vol = causal_by_sym[sym][-1].volume
            cap = int(prev_vol * config.participation_limit)
            if tgt_w == 0 and cur_shares > 0:
                qty = min(cur_shares, cap) if cap > 0 else 0
                if qty > 0:
                    report['proposals'].append({
                        'symbol': sym, 'side': 'SELL', 'quantity': qty,
                        'reference_price': bid, 'estimated_notional': Decimal(qty) * bid,
                    })
            elif abs(tgt_w - cur_w) >= band or (tgt_w > 0 and cur_shares == 0):
                target_shares = min(config.max_shares_per_asset, int((effective_nav * tgt_w) / ask))
                delta = target_shares - cur_shares
                if delta < 0:
                    qty = min(cur_shares, -delta, cap)
                    if qty > 0:
                        report['proposals'].append({
                            'symbol': sym, 'side': 'SELL', 'quantity': qty,
                            'reference_price': bid, 'estimated_notional': Decimal(qty) * bid,
                        })
                elif delta > 0 and not entry_halted:
                    max_notional_qty = int(config.max_order_notional / ask)
                    cash_qty = int(settled_avail / ask)
                    qty = min(delta, max_notional_qty, cash_qty, cap)
                    if qty > 0:
                        notional = Decimal(qty) * ask
                        settled_avail -= notional
                        report['proposals'].append({
                            'symbol': sym, 'side': 'BUY', 'quantity': qty,
                            'reference_price': ask, 'estimated_notional': notional,
                        })
        report['status'] = 'PROPOSED' if report['proposals'] else 'HOLD'

    report['decision_id'] = decision_digest(report)
    return report


class MultiAssetLedger:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def _transaction(self):
        try:
            with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
                connection.execute('PRAGMA synchronous=FULL')
                connection.execute('PRAGMA fullfsync=ON')
                connection.execute('BEGIN IMMEDIATE')
                connection.execute('CREATE TABLE IF NOT EXISTS portfolio_decisions ('
                                   'account TEXT NOT NULL CHECK(account="SIM"), '
                                   'execution_session TEXT NOT NULL PRIMARY KEY, '
                                   'input_id TEXT NOT NULL, decision_id TEXT NOT NULL, '
                                   'report BLOB NOT NULL, report_sha256 TEXT NOT NULL)')
                yield connection
        except sqlite3.Error as error:
            raise InputError(f'multi-asset ledger error: {error}') from error

    @staticmethod
    def _rows(connection):
        rows = []
        for account, key, input_id, stored_id, content, checksum in connection.execute(
                'SELECT account, execution_session, input_id, decision_id, report, report_sha256 '
                'FROM portfolio_decisions ORDER BY execution_session'):
            iso_date(key, 'ledger session')
            report = json.loads(content.decode('utf-8'), object_pairs_hook=_pairs)
            valid = (hashlib.sha256(content).hexdigest() == checksum
                     and canonical_json(report).encode() == content
                     and report.get('decision_id') == stored_id == decision_digest(report)
                     and account == 'SIM' and report.get('mode') == 'offline_multi_asset_shadow'
                     and report.get('execution_session') == key)
            if not valid:
                raise InputError('corrupt multi-asset ledger report')
            rows.append((key, input_id, report, content))
        return rows

    @staticmethod
    def _memory(rows):
        peak, maximum, halted, previous = Decimal(0), Decimal(0), False, None
        for key, _, report, _ in rows:
            mem = report['risk_memory']
            next_peak = Decimal(mem['peak_nav'])
            next_max = Decimal(mem['maximum_drawdown'])
            if next_peak < peak or next_max < maximum or (halted and not mem['entry_halted']) or mem['previous_session'] != previous:
                raise InputError('corrupt multi-asset risk memory')
            peak, maximum, halted, previous = next_peak, next_max, mem['entry_halted'], key
        return {'peak_nav': peak, 'maximum_drawdown': maximum, 'entry_halted': halted, 'previous_session': previous}

    def plan(self, universe, config, schedule, snapshot, source_hashes=None):
        key = snapshot['execution_session'].isoformat()
        input_id = hashlib.sha256(canonical_json({
            'config': asdict(config), 'schedule': schedule, 'snapshot': snapshot,
            'metadata': universe['metadata'], 'sources': source_hashes or {},
        }).encode()).hexdigest()
        with self._transaction() as connection:
            rows = self._rows(connection)
            memory = self._memory(rows)
            for session, frozen_input, _, content in rows:
                if session == key:
                    if frozen_input != input_id:
                        raise InputError('session decision conflict: inputs are already frozen')
                    return content
            if rows and key <= rows[-1][0]:
                raise InputError('new decisions must be chronological')
            report = plan_portfolio_session(universe, config, schedule, snapshot, source_hashes, memory)
            content = canonical_json(report).encode('utf-8')
            connection.execute('INSERT INTO portfolio_decisions VALUES (?,?,?,?,?,?)',
                               ('SIM', key, input_id, report['decision_id'], content, hashlib.sha256(content).hexdigest()))
            return content
