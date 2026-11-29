"""Multi-asset diversified trend portfolio with inverse-volatility sizing and T+1 cash rules."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from quant_core.risk import DrawdownState, check_order_limits
from quant_core.serde import InputError, decimal_value, fixed_decimal, strict_keys, whole
from .config import CostConfig
from .costs import estimate_fill
from .strategy import TrendSignal, adaptive_trend_signals, calendar_period_ends, trailing_volatility

ZERO = Decimal(0)
ONE = Decimal(1)


@dataclass(frozen=True)
class PortfolioReceivable:
    symbol: str
    pay_date: date
    amount: Decimal


@dataclass(frozen=True)
class UnsettledSale:
    settles_on: date
    amount: Decimal


@dataclass(frozen=True)
class PortfolioConfig:
    schema_version: int
    mode: str
    symbols: tuple[str, ...]
    defensive_symbol: str | None
    initial_cash: Decimal
    lookback: int
    vol_lookback: int
    band_bps: int
    confirm_days: int
    cadence: str
    weighting: str
    target_gross_fraction: Decimal
    max_asset_fraction: Decimal
    max_shares_per_asset: int
    max_order_notional: Decimal
    max_drawdown: Decimal
    participation_limit: Decimal
    rebalance_band_bps: int
    settlement_days: int
    cash_yield_annual_bps: Decimal
    costs: CostConfig


def parse_portfolio_config(raw):
    fields = set(PortfolioConfig.__dataclass_fields__)
    strict_keys(raw, fields, 'portfolio configuration')
    if type(raw['schema_version']) is not int or raw['schema_version'] != 1:
        raise InputError('unsupported portfolio configuration schema')
    if raw['mode'] != 'simulation':
        raise InputError('only offline simulation mode is supported')
    symbols = raw['symbols']
    if not isinstance(symbols, list) or not symbols or len(set(symbols)) != len(symbols):
        raise InputError('symbols: nonempty unique list required')
    if any(not isinstance(s, str) or not s.strip() for s in symbols):
        raise InputError('symbols must be nonempty ticker strings')
    defensive = raw['defensive_symbol']
    if defensive is not None and (not isinstance(defensive, str) or not defensive.strip() or defensive in symbols):
        raise InputError('defensive_symbol must be null or a ticker distinct from risk symbols')
    if raw['cadence'] not in ('daily', 'weekly_end', 'monthly_end'):
        raise InputError('cadence must be daily, weekly_end, or monthly_end')
    if raw['weighting'] not in ('equal_weight', 'inverse_volatility', 'risk_parity_corr'):
        raise InputError('weighting must be equal_weight, inverse_volatility, or risk_parity_corr')
    strict_keys(raw['costs'], CostConfig.__dataclass_fields__, 'costs')
    costs = CostConfig(**{key: decimal_value(value, key) for key, value in raw['costs'].items()})
    if (costs.half_spread_bps + costs.slippage_bps + costs.impact_bps) * 5 >= 10000:
        raise InputError('cost stress would make sell fill price nonpositive')
    initial_cash = decimal_value(raw['initial_cash'], 'initial_cash', positive=True)
    target_gross = decimal_value(raw['target_gross_fraction'], 'target_gross_fraction', positive=True)
    max_asset = decimal_value(raw['max_asset_fraction'], 'max_asset_fraction', positive=True)
    max_notional = decimal_value(raw['max_order_notional'], 'max_order_notional', positive=True)
    max_dd = decimal_value(raw['max_drawdown'], 'max_drawdown', positive=True)
    participation = decimal_value(raw['participation_limit'], 'participation_limit', positive=True)
    cash_yield = decimal_value(raw['cash_yield_annual_bps'], 'cash_yield_annual_bps')
    if target_gross > ONE or max_asset > ONE or max_dd > ONE or participation > ONE:
        raise InputError('exposure, drawdown, and participation fractions must be <= 1')
    return PortfolioConfig(
        schema_version=1,
        mode='simulation',
        symbols=tuple(symbols),
        defensive_symbol=defensive,
        initial_cash=initial_cash,
        lookback=whole(raw['lookback'], 'lookback', minimum=2),
        vol_lookback=whole(raw['vol_lookback'], 'vol_lookback', minimum=2),
        band_bps=whole(raw['band_bps'], 'band_bps', minimum=0, maximum=5000),
        confirm_days=whole(raw['confirm_days'], 'confirm_days', minimum=1, maximum=60),
        cadence=raw['cadence'],
        weighting=raw['weighting'],
        target_gross_fraction=target_gross,
        max_asset_fraction=max_asset,
        max_shares_per_asset=whole(raw['max_shares_per_asset'], 'max_shares_per_asset'),
        max_order_notional=max_notional,
        max_drawdown=max_dd,
        participation_limit=participation,
        rebalance_band_bps=whole(raw['rebalance_band_bps'], 'rebalance_band_bps', minimum=0, maximum=5000),
        settlement_days=whole(raw['settlement_days'], 'settlement_days', minimum=0, maximum=5),
        cash_yield_annual_bps=cash_yield,
        costs=costs,
    )


def _corr_load_penalties(datasets, active, index, lookback):
    """Compute causal correlation load (>= 0.25) across active assets using bars strictly before `index`."""
    if len(active) <= 1 or datasets is None:
        return {sym: ONE for sym in active}
    start_k = max(1, index - lookback)
    ret_map = {}
    for sym in active:
        bars = datasets[sym].bars
        ret_map[sym] = [
            float((bars[k].close + bars[k].dividend) / bars[k - 1].close - ONE)
            for k in range(start_k, index)
        ]
    n = min(len(v) for v in ret_map.values())
    if n < 5:
        return {sym: ONE for sym in active}
    means = {sym: sum(ret_map[sym][-n:]) / n for sym in active}
    stds = {}
    for sym in active:
        xs = ret_map[sym][-n:]
        m = means[sym]
        var = sum((x - m) ** 2 for x in xs)
        stds[sym] = var ** 0.5
    loads = {}
    for sym_i in active:
        total_pos_corr = 0.0
        for sym_j in active:
            if sym_i == sym_j:
                total_pos_corr += 1.0
            elif stds[sym_i] > 0.0 and stds[sym_j] > 0.0:
                xi = ret_map[sym_i][-n:]
                xj = ret_map[sym_j][-n:]
                cov = sum((a - means[sym_i]) * (b - means[sym_j]) for a, b in zip(xi, xj))
                corr = cov / (stds[sym_i] * stds[sym_j])
                total_pos_corr += max(0.0, corr)
        avg_load = max(0.25, total_pos_corr / len(active))
        loads[sym_i] = Decimal(str(round(avg_load, 6)))
    return loads


def _target_weights(index, config, signals_map, vols_map, datasets=None):
    """Compute causal prior-close target weights across active risk assets + defensive sleeve."""
    active = [sym for sym in config.symbols if signals_map[sym][index - 1] == TrendSignal.LONG]
    weights = {sym: ZERO for sym in config.symbols}
    if config.defensive_symbol is not None:
        weights[config.defensive_symbol] = ZERO
    if active:
        if config.weighting == 'equal_weight':
            raw_w = {sym: ONE / Decimal(len(config.symbols)) for sym in active}
        else:
            inv_vols = {}
            corr_loads = (
                _corr_load_penalties(datasets, active, index, config.vol_lookback)
                if config.weighting == 'risk_parity_corr' else {sym: ONE for sym in config.symbols}
            )
            for sym in config.symbols:
                vol = vols_map[sym][index - 1]
                penalty = corr_loads.get(sym, ONE)
                if vol is None or vol <= ZERO:
                    inv_vols[sym] = ONE / penalty
                else:
                    inv_vols[sym] = (ONE / vol) / penalty
            total_inv = sum(inv_vols.values(), ZERO)
            raw_w = {sym: (inv_vols[sym] / total_inv) if total_inv > 0 else ZERO for sym in active}
        gross = ZERO
        for sym, w in raw_w.items():
            capped = min(w * config.target_gross_fraction, config.max_asset_fraction)
            weights[sym] = capped
            gross += capped
        if gross > config.target_gross_fraction and gross > ZERO:
            scale = config.target_gross_fraction / gross
            for sym in active:
                weights[sym] *= scale
            gross = config.target_gross_fraction
    else:
        gross = ZERO

    if config.defensive_symbol is not None:
        leftover = max(ZERO, config.target_gross_fraction - gross)
        # Allow defensive T-bill ETF to hold the full defensive sleeve up to target_gross_fraction.
        weights[config.defensive_symbol] = leftover
    return weights


@fixed_decimal
def simulate_portfolio(datasets, config, evaluation_start, *, strategy='trend', multiplier=1):
    """Simulate a multi-asset trend portfolio with T+1 cash settlement and risk limits."""
    if config.mode != 'simulation':
        raise InputError('only offline simulation mode is supported')
    if strategy not in ('trend', 'equal_buy_hold'):
        raise InputError('unknown portfolio strategy')
    if type(multiplier) is not int or multiplier not in (1, 2, 5):
        raise InputError('unknown cost scenario multiplier')

    all_symbols = (*config.symbols, config.defensive_symbol) if config.defensive_symbol else config.symbols
    missing = [sym for sym in all_symbols if sym not in datasets]
    if missing:
        raise InputError(f'missing datasets for portfolio symbols: {missing}')

    ref_sessions = tuple(bar.session for bar in datasets[all_symbols[0]].bars)
    for sym in all_symbols[1:]:
        if tuple(bar.session for bar in datasets[sym].bars) != ref_sessions:
            raise InputError(f'aligned exchange sessions required across universe ({sym})')
    if evaluation_start not in ref_sessions:
        raise InputError('evaluation start must be a supplied session')
    start = ref_sessions.index(evaluation_start)
    warmup_req = max(config.lookback, config.vol_lookback)
    if start < warmup_req:
        raise InputError(f'evaluation start requires at least {warmup_req} warmup sessions')

    period_ends = calendar_period_ends(ref_sessions, config.cadence)
    signals_map = {
        sym: adaptive_trend_signals(
            datasets[sym].bars, config.lookback, band_bps=config.band_bps,
            confirm_days=config.confirm_days, cadence=config.cadence, period_ends=period_ends,
        )
        for sym in config.symbols
    }
    vols_map = {sym: trailing_volatility(datasets[sym].bars, config.vol_lookback) for sym in config.symbols}

    settled_cash = config.initial_cash
    unsettled_sales = []
    shares = {sym: 0 for sym in all_symbols}
    receivables = []
    drawdown = DrawdownState(config.initial_cash, ZERO, False)
    trades, rejections, equity_curve = [], [], []
    fees_paid = friction_paid = cash_yield_earned = ZERO
    daily_yield_rate = config.cash_yield_annual_bps / Decimal(10000) / Decimal(252)
    rebalance_band = Decimal(config.rebalance_band_bps) / Decimal(10000)

    for index in range(start, len(ref_sessions)):
        session = ref_sessions[index]
        # Settle prior sales and dividend receivables before opening orders.
        settled_now = sum((u.amount for u in unsettled_sales if u.settles_on <= session), ZERO)
        unsettled_sales = [u for u in unsettled_sales if u.settles_on > session]
        settled_cash += settled_now

        paid_divs = sum((r.amount for r in receivables if r.pay_date <= session), ZERO)
        receivables = [r for r in receivables if r.pay_date > session]
        settled_cash += paid_divs

        if daily_yield_rate > 0 and settled_cash > 0:
            yield_accrued = settled_cash * daily_yield_rate
            settled_cash += yield_accrued
            cash_yield_earned += yield_accrued

        for sym in all_symbols:
            bar = datasets[sym].bars[index]
            if bar.dividend and shares[sym]:
                receivables.append(PortfolioReceivable(sym, bar.dividend_pay_date, shares[sym] * bar.dividend))

        unsettled_cash = sum((u.amount for u in unsettled_sales), ZERO)
        unpaid_divs = sum((r.amount for r in receivables), ZERO)
        open_holdings_val = sum((shares[sym] * datasets[sym].bars[index].open for sym in all_symbols), ZERO)
        open_nav = settled_cash + unsettled_cash + unpaid_divs + open_holdings_val
        drawdown = drawdown.mark(open_nav, config.max_drawdown)

        if strategy == 'trend':
            targets = _target_weights(index, config, signals_map, vols_map, datasets=datasets)
        else:
            eq_w = config.target_gross_fraction / Decimal(len(config.symbols))
            targets = {sym: min(eq_w, config.max_asset_fraction) for sym in config.symbols}
            if config.defensive_symbol is not None:
                targets[config.defensive_symbol] = ZERO

        # Decide trades on rebalance cadence (or urgent exit when trend turns CASH / warmup).
        is_rebalance = config.cadence == 'daily' or ref_sessions[index - 1] in period_ends
        desired_deltas = {}
        prev_holdings = sum(
            (shares[sym] * datasets[sym].bars[index - 1].close for sym in all_symbols),
            ZERO,
        )
        prev_nav = settled_cash + unsettled_cash + unpaid_divs + prev_holdings

        for sym in all_symbols:
            bar = datasets[sym].bars[index]
            prev_bar = datasets[sym].bars[index - 1]
            cur_val = shares[sym] * prev_bar.close
            cur_w = (cur_val / prev_nav) if prev_nav > 0 else ZERO
            tgt_w = targets[sym]
            # Always exit immediately if trend signal turned CASH (target == 0); otherwise honor drift band & cadence.
            if tgt_w == ZERO and shares[sym] > 0:
                desired_deltas[sym] = -shares[sym]
            elif is_rebalance or (strategy == 'equal_buy_hold' and shares[sym] == 0):
                if abs(tgt_w - cur_w) >= rebalance_band or (tgt_w > ZERO and shares[sym] == 0):
                    target_shares = int((prev_nav * tgt_w) / prev_bar.close)
                    desired_deltas[sym] = target_shares - shares[sym]
                else:
                    desired_deltas[sym] = 0
            else:
                desired_deltas[sym] = 0

        # Execute SELLs first so exits proceed cleanly even under buy halt; T+1 keeps proceeds unsettled until settlement_days.
        sell_syms = [sym for sym in all_symbols if desired_deltas[sym] < 0]
        buy_syms = [sym for sym in all_symbols if desired_deltas[sym] > 0]

        for sym in sell_syms:
            qty = min(shares[sym], -desired_deltas[sym])
            if qty <= 0:
                continue
            bar = datasets[sym].bars[index]
            prev_bar = datasets[sym].bars[index - 1]
            cap = int(prev_bar.volume * config.participation_limit)
            exec_qty = min(qty, cap)
            if exec_qty <= 0:
                rejections.append({'session': session, 'symbol': sym, 'side': 'SELL',
                                   'requested': qty, 'reason': 'CAPACITY_LIMIT'})
                continue
            fill = estimate_fill('SELL', exec_qty, bar.open, config.costs, multiplier)
            ok, reason = check_order_limits(
                side='SELL', quantity=exec_qty, price=fill.price, cash=settled_cash,
                shares=shares[sym], nav=open_nav, max_units=config.max_shares_per_asset,
                max_order_notional=config.max_order_notional, halted=drawdown.halted,
            )
            if not ok or fill.notional <= fill.fees:
                rejections.append({'session': session, 'symbol': sym, 'side': 'SELL',
                                   'requested': exec_qty, 'reason': reason if not ok else 'NONPOSITIVE_PROCEEDS'})
                continue
            proceeds = fill.notional - fill.fees
            shares[sym] -= exec_qty
            if config.settlement_days == 0 or index + config.settlement_days >= len(ref_sessions):
                if config.settlement_days == 0:
                    settled_cash += proceeds
                else:
                    settle_day = date.fromordinal(session.toordinal() + config.settlement_days)
                    unsettled_sales.append(UnsettledSale(settle_day, proceeds))
            else:
                settle_day = ref_sessions[index + config.settlement_days]
                unsettled_sales.append(UnsettledSale(settle_day, proceeds))
            fees_paid += fill.fees
            friction_paid += fill.friction
            trades.append({
                'session': session, 'symbol': sym, 'side': 'SELL',
                'quantity': exec_qty, 'fill_price': fill.price, 'reference_open': bar.open,
                'fees': fill.fees, 'price_friction': fill.friction,
            })

        # Execute BUYs only using settled cash and when not drawdown-halted.
        for sym in buy_syms:
            req_qty = desired_deltas[sym]
            if drawdown.halted:
                rejections.append({'session': session, 'symbol': sym, 'side': 'BUY',
                                   'requested': req_qty, 'reason': 'HALTED'})
                continue
            bar = datasets[sym].bars[index]
            prev_bar = datasets[sym].bars[index - 1]
            max_cap = int(prev_bar.volume * config.participation_limit)
            max_by_asset_shares = max(0, config.max_shares_per_asset - shares[sym])
            upper = min(req_qty, max_cap, max_by_asset_shares)
            if upper <= 0:
                rejections.append({'session': session, 'symbol': sym, 'side': 'BUY',
                                   'requested': req_qty, 'reason': 'CAPACITY_OR_SHARE_LIMIT'})
                continue
            # Binary search largest affordable whole-share entry within settled_cash & exposure cap.
            low, high = 0, upper
            chosen_fill = None
            while low < high:
                mid = (low + high + 1) // 2
                fill = estimate_fill('BUY', mid, bar.open, config.costs, multiplier)
                asset_limit = ONE if sym == config.defensive_symbol else config.max_asset_fraction
                ok, _ = check_order_limits(
                    side='BUY', quantity=mid, price=fill.price, cash=settled_cash,
                    shares=shares[sym], nav=open_nav, max_units=config.max_shares_per_asset,
                    max_order_notional=config.max_order_notional,
                    max_position_fraction=asset_limit, halted=drawdown.halted,
                )
                if ok and (fill.notional + fill.fees <= settled_cash):
                    low = mid
                    chosen_fill = fill
                else:
                    high = mid - 1
            if low <= 0 or chosen_fill is None:
                rejections.append({'session': session, 'symbol': sym, 'side': 'BUY',
                                   'requested': req_qty, 'reason': 'CASH_OR_LIMIT'})
                continue
            settled_cash -= (chosen_fill.notional + chosen_fill.fees)
            shares[sym] += low
            fees_paid += chosen_fill.fees
            friction_paid += chosen_fill.friction
            trades.append({
                'session': session, 'symbol': sym, 'side': 'BUY',
                'quantity': low, 'fill_price': chosen_fill.price, 'reference_open': bar.open,
                'fees': chosen_fill.fees, 'price_friction': chosen_fill.friction,
            })

        unsettled_cash = sum((u.amount for u in unsettled_sales), ZERO)
        unpaid_divs = sum((r.amount for r in receivables), ZERO)
        close_holdings_val = sum((shares[sym] * datasets[sym].bars[index].close for sym in all_symbols), ZERO)
        nav = settled_cash + unsettled_cash + unpaid_divs + close_holdings_val
        drawdown = drawdown.mark(nav, config.max_drawdown)
        equity_curve.append({
            'session': session, 'open_nav': open_nav, 'nav': nav,
            'settled_cash': settled_cash, 'unsettled_cash': unsettled_cash,
            'receivables': unpaid_divs, 'halted': drawdown.halted,
            'positions': {sym: shares[sym] for sym in all_symbols},
        })

    final = equity_curve[-1]
    return {
        'strategy': f'multi_asset_{config.weighting}_{config.lookback}' if strategy == 'trend' else 'equal_weight_buy_hold',
        'symbols': list(all_symbols),
        'evaluation_start': evaluation_start,
        'evaluation_end': ref_sessions[-1],
        'evaluated_sessions': len(equity_curve),
        'total_return': final['nav'] / config.initial_cash - ONE,
        'maximum_drawdown': drawdown.maximum,
        'halted': drawdown.halted,
        'fees_paid': fees_paid,
        'price_friction': friction_paid,
        'modeled_execution_cost': fees_paid + friction_paid,
        'cash_yield_earned': cash_yield_earned,
        'trade_count': len(trades),
        'rejection_count': len(rejections),
        'trades': trades,
        'rejections': rejections,
        'equity_curve': equity_curve,
        'final': {
            'settled_cash': final['settled_cash'],
            'unsettled_cash': final['unsettled_cash'],
            'receivables': final['receivables'],
            'nav': final['nav'],
            'positions': final['positions'],
        },
    }


@fixed_decimal
def run_multi_asset_research(universe, config, evaluation_start):
    datasets = universe['datasets']
    return {
        'schema_version': 1,
        'mode': 'offline_multi_asset_research',
        'strategy_validation': 'unproven',
        'data_kind': universe['metadata']['kind'],
        'universe_symbols': list(datasets.keys()),
        'scenarios': [
            {
                'cost_multiplier': multiplier,
                'portfolio': simulate_portfolio(datasets, config, evaluation_start,
                                                strategy='trend', multiplier=multiplier),
                'benchmark_equal_hold': simulate_portfolio(datasets, config, evaluation_start,
                                                           strategy='equal_buy_hold', multiplier=multiplier),
            }
            for multiplier in (1, 2, 5)
        ],
    }
