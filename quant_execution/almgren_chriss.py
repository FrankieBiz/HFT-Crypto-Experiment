"""Closed-form Almgren-Chriss execution trajectories and Implementation Shortfall attribution.

Mathematical planning tool only; empirical impact coefficients require measured fill calibration.
No slippage reduction is guaranteed.
"""

from decimal import Decimal
import math

from quant_core.serde import InputError, decimal_value, fixed_decimal, strict_keys, whole

LIMITATIONS = [
    'Discrete Almgren-Chriss scheduling assumes stationary Brownian volatility and linear impact coefficients.',
    'Square-root ADV calibration is an illustrative prior, not empirically calibrated to a specific broker route.',
    'No fill certainty, queue priority, or guaranteed slippage reduction is claimed.',
]


def _integer_allocation(float_weights, total_shares):
    """Largest-remainder integer share allocation summing strictly to total_shares."""
    raw = [w * total_shares for w in float_weights]
    floors = [int(math.floor(x)) for x in raw]
    deficit = total_shares - sum(floors)
    remainders = sorted(range(len(raw)), key=lambda i: (-(raw[i] - floors[i]), i))
    for i in remainders[:deficit]:
        floors[i] += 1
    return floors


@fixed_decimal
def almgren_chriss_schedule(*, total_shares, horizon_seconds, intervals, arrival_price,
                            daily_volatility, adv_shares, temporary_impact_eta,
                            permanent_impact_gamma=Decimal(0), risk_aversion=Decimal(0)):
    """Compute exact discrete Almgren-Chriss execution schedule & efficient frontier."""
    whole(total_shares, 'total_shares', minimum=1, maximum=10_000_000)
    whole(horizon_seconds, 'horizon_seconds', minimum=1, maximum=23400)
    whole(intervals, 'intervals', minimum=1, maximum=1000)
    if type(arrival_price) is not Decimal or not arrival_price.is_finite() or arrival_price <= 0:
        raise InputError('arrival_price must be finite positive Decimal')
    if type(daily_volatility) is not Decimal or not daily_volatility.is_finite() or daily_volatility <= 0:
        raise InputError('daily_volatility must be finite positive Decimal')
    whole(adv_shares, 'adv_shares', minimum=1, maximum=10**12)
    if type(temporary_impact_eta) is not Decimal or not temporary_impact_eta.is_finite() or temporary_impact_eta <= 0:
        raise InputError('temporary_impact_eta must be finite positive Decimal')
    if type(permanent_impact_gamma) is not Decimal or not permanent_impact_gamma.is_finite() or permanent_impact_gamma < 0:
        raise InputError('permanent_impact_gamma must be finite nonnegative Decimal')
    if type(risk_aversion) is not Decimal or not risk_aversion.is_finite() or risk_aversion < 0:
        raise InputError('risk_aversion must be finite nonnegative Decimal')

    tau = horizon_seconds / float(intervals)
    t_total = float(horizon_seconds)
    # Volatility in $/share per sqrt(second), scaled from 23400-second regular session.
    sigma_sec = float(arrival_price * daily_volatility) / math.sqrt(23400.0)
    eta = float(temporary_impact_eta)
    gamma = float(permanent_impact_gamma)
    lam = float(risk_aversion)
    eta_tilde = eta - 0.5 * gamma * tau
    if eta_tilde <= 0.0:
        eta_tilde = eta

    def trajectory(lam_val):
        if lam_val <= 0.0:
            weights = [1.0 / intervals] * intervals
        else:
            kappa_sq = (lam_val * (sigma_sec ** 2)) / eta_tilde
            # Discrete Almgren-Chriss kappa via sinh/cosh relation.
            kappa = math.acosh(0.5 * kappa_sq * (tau ** 2) + 1.0) / tau
            denom = math.sinh(kappa * t_total)
            if denom <= 0.0:
                weights = [1.0 / intervals] * intervals
            else:
                x_levels = [math.sinh(kappa * (t_total - j * tau)) / denom for j in range(intervals + 1)]
                weights = [max(0.0, x_levels[j] - x_levels[j + 1]) for j in range(intervals)]
                s = sum(weights)
                weights = [w / s for w in weights] if s > 0 else [1.0 / intervals] * intervals
        shares_plan = _integer_allocation(weights, total_shares)
        rem = total_shares
        rows = []
        exp_temp = 0.0
        exp_var = 0.0
        for idx, n_j in enumerate(shares_plan, start=1):
            rem -= n_j
            exp_temp += eta * ((n_j / tau) ** 2) * tau
            exp_var += (sigma_sec ** 2) * (rem ** 2) * tau
            rows.append({
                'slice': idx,
                'elapsed_seconds': round(idx * tau, 3),
                'shares': n_j,
                'remaining_shares': rem,
                'cumulative_fraction': Decimal(str(round((total_shares - rem) / total_shares, 6))),
            })
        exp_perm = 0.5 * gamma * (total_shares ** 2)
        exp_cost = exp_perm + exp_temp
        notional = float(arrival_price) * total_shares
        # Square-root ADV diagnostic prefactor (Y=0.5 illustrative reference).
        sqrt_adv_bps = 0.5 * float(daily_volatility) * math.sqrt(total_shares / float(adv_shares)) * 10000.0
        return {
            'risk_aversion': Decimal(str(lam_val)),
            'expected_cost_dollars': Decimal(str(round(exp_cost, 6))),
            'expected_cost_bps': Decimal(str(round((exp_cost / notional) * 10000.0, 6))),
            'shortfall_std_dollars': Decimal(str(round(math.sqrt(exp_var), 6))),
            'sqrt_adv_reference_bps': Decimal(str(round(sqrt_adv_bps, 4))),
            'schedule': rows,
        }

    primary = trajectory(lam)
    frontier_lambdas = sorted({0.0, 1e-6, 1e-5, 1e-4, 1e-3, lam})
    frontier = [
        {k: v for k, v in trajectory(lval).items() if k != 'schedule'}
        for lval in frontier_lambdas
    ]
    return {
        'schema_version': 1,
        'mode': 'offline_execution_plan',
        'model': 'almgren_chriss_discrete',
        'total_shares': total_shares,
        'horizon_seconds': horizon_seconds,
        'intervals': intervals,
        'arrival_price': arrival_price,
        'adv_shares': adv_shares,
        'primary': primary,
        'efficient_frontier': frontier,
        'limitations': LIMITATIONS,
    }


@fixed_decimal
def analyze_shortfall(*, side, arrival_price, decision_shares, fills, benchmark_close=None):
    """Decompose Implementation Shortfall vs arrival price (Delay/Impact + Unfilled + Fees)."""
    if side not in ('BUY', 'SELL'):
        raise InputError('side must be BUY or SELL')
    if type(arrival_price) is not Decimal or not arrival_price.is_finite() or arrival_price <= 0:
        raise InputError('arrival_price must be positive finite Decimal')
    whole(decision_shares, 'decision_shares')
    if not isinstance(fills, list) or not fills:
        raise InputError('nonempty fills list required')
    sign = Decimal(1) if side == 'BUY' else Decimal(-1)
    filled_shares = 0
    fill_notional = Decimal(0)
    total_fees = Decimal(0)
    for item in fills:
        strict_keys(item, ('quantity', 'price', 'fees'), 'fill')
        qty = whole(item['quantity'], 'fill.quantity')
        px = decimal_value(str(item['price']), 'fill.price', positive=True)
        fees = decimal_value(str(item['fees']), 'fill.fees')
        filled_shares += qty
        fill_notional += qty * px
        total_fees += fees
    if filled_shares > decision_shares:
        raise InputError('filled_shares cannot exceed decision_shares')
    vwap = fill_notional / Decimal(filled_shares)
    exec_slippage = sign * (vwap - arrival_price) * Decimal(filled_shares)
    unfilled = decision_shares - filled_shares
    opportunity_cost = Decimal(0)
    if unfilled > 0 and benchmark_close is not None:
        if type(benchmark_close) is not Decimal or not benchmark_close.is_finite() or benchmark_close <= 0:
            raise InputError('benchmark_close must be positive finite Decimal')
        opportunity_cost = sign * (benchmark_close - arrival_price) * Decimal(unfilled)
    total_is = exec_slippage + opportunity_cost + total_fees
    paper_notional = arrival_price * Decimal(decision_shares)
    is_bps = (total_is / paper_notional) * Decimal(10000)
    return {
        'schema_version': 1,
        'side': side,
        'decision_shares': decision_shares,
        'filled_shares': filled_shares,
        'unfilled_shares': unfilled,
        'arrival_price': arrival_price,
        'realized_vwap': vwap,
        'execution_slippage_dollars': exec_slippage,
        'opportunity_cost_dollars': opportunity_cost,
        'explicit_fees_dollars': total_fees,
        'total_implementation_shortfall_dollars': total_is,
        'total_implementation_shortfall_bps': is_bps,
    }


def parse_plan_config(raw):
    strict_keys(raw, ('schema_version', 'total_shares', 'horizon_seconds', 'intervals',
                      'arrival_price', 'daily_volatility', 'adv_shares',
                      'temporary_impact_eta', 'permanent_impact_gamma', 'risk_aversion'), 'execution plan config')
    if type(raw['schema_version']) is not int or raw['schema_version'] != 1:
        raise InputError('unsupported execution plan schema')
    return {
        'total_shares': whole(raw['total_shares'], 'total_shares'),
        'horizon_seconds': whole(raw['horizon_seconds'], 'horizon_seconds'),
        'intervals': whole(raw['intervals'], 'intervals'),
        'arrival_price': decimal_value(raw['arrival_price'], 'arrival_price', positive=True),
        'daily_volatility': decimal_value(raw['daily_volatility'], 'daily_volatility', positive=True),
        'adv_shares': whole(raw['adv_shares'], 'adv_shares'),
        'temporary_impact_eta': decimal_value(raw['temporary_impact_eta'], 'temporary_impact_eta', positive=True),
        'permanent_impact_gamma': decimal_value(raw['permanent_impact_gamma'], 'permanent_impact_gamma'),
        'risk_aversion': decimal_value(raw['risk_aversion'], 'risk_aversion'),
    }


@fixed_decimal
def slice_shadow_proposal(proposal, *, daily_volume, daily_volatility=Decimal('0.012'),
                          horizon_seconds=1800, intervals=6, risk_aversion=Decimal('0.0002')):
    """Derive a child Almgren-Chriss execution schedule for an offline shadow BUY/SELL proposal."""
    if not isinstance(proposal, dict) or proposal.get('side') not in ('BUY', 'SELL'):
        raise InputError('proposal dict with side BUY/SELL required')
    shares = whole(proposal.get('quantity'), 'proposal quantity')
    ref_price = proposal.get('reference_price')
    px = ref_price if isinstance(ref_price, Decimal) else decimal_value(str(ref_price), 'reference_price', positive=True)
    vol_adv = whole(daily_volume, 'daily_volume', minimum=100)
    # Calibrate temporary impact eta heuristically to avoid division by tiny Adv; planning only.
    eta = max(Decimal('0.0001'), (px * daily_volatility) / Decimal(max(1000, vol_adv // 50)))
    gamma = eta / Decimal(5)
    plan = almgren_chriss_schedule(
        total_shares=shares,
        horizon_seconds=horizon_seconds,
        intervals=min(intervals, max(1, shares)),
        arrival_price=px,
        daily_volatility=daily_volatility,
        adv_shares=vol_adv,
        temporary_impact_eta=eta,
        permanent_impact_gamma=gamma,
        risk_aversion=risk_aversion,
    )
    plan['side'] = proposal['side']
    plan['scope'] = 'offline_shadow_slicing_guidance'
    return plan
