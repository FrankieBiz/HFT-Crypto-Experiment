"""Event-driven intraday replay with T+1 cash settlement and 12-cell delay stress."""

from dataclasses import dataclass
from decimal import Decimal
import math

from quant_core.serde import InputError, fixed_decimal, whole
from .features import ONE_SECOND_NS, build_grid_observations, transform_features
from .labels import _as_of_quote
from .model import predict_ridge

SENSITIVITY_EXEC_MS = (10, 100, 500, 1000)
SENSITIVITY_FEED_MS = (0, 100, 500)


@dataclass(frozen=True)
class ReplayPolicy:
    quantity: int
    initial_settled_cash: Decimal
    cost_per_share_round_trip: Decimal
    commission_per_order: Decimal
    uncertainty_buffer_per_share: Decimal
    max_participation: Decimal
    l_entry_ns: int
    l_response_ns: int
    horizon_ns: int
    l_exit_ns: int
    max_quote_age_ns: int = 5 * ONE_SECOND_NS
    feed_delay_ns: int = 0
    end_entry_cutoff_ns: int = 300 * ONE_SECOND_NS


@fixed_decimal
def replay_session(events, *, session, grid_start_ns, grid_end_ns, model, scaler, policy,
                   initial_settled_cash=None):
    """Replay one trading session causally under T+1 settled cash and delayed arrival."""
    whole(policy.quantity, 'quantity', minimum=1)
    settled_cash = policy.initial_settled_cash if initial_settled_cash is None else initial_settled_cash
    unsettled_proceeds = Decimal(0)
    session_events = [e for e in events if e.session == session]
    if not session_events:
        raise InputError(f'missing events for session {session}')

    obs_list = build_grid_observations(
        session_events, session=session, grid_start_ns=grid_start_ns, grid_end_ns=grid_end_ns,
        max_quote_age_ns=policy.max_quote_age_ns, feed_delay_ns=policy.feed_delay_ns,
    )
    in_hint = 0
    out_hint = 0
    obs_by_ts = {obs.ts_ns: obs for obs in obs_list}
    entry_cutoff_ts = grid_end_ns - policy.end_entry_cutoff_ns

    opportunities = 0
    abstentions = 0
    settlement_blocked = 0
    order_attempts = 0
    partial_fills = 0
    completed_round_trips = 0
    gross_pnl = Decimal(0)
    variable_cost = Decimal(0)
    unbounded = False
    quality_notes = []
    busy_until_ns = -1

    for obs in obs_list:
        if obs.ts_ns > entry_cutoff_ts or obs.ts_ns < busy_until_ns:
            continue
        vec = transform_features(obs, model.feature_keys, scaler)
        if vec is None:
            continue
        opportunities += 1
        pred = Decimal(str(round(predict_ridge(model, vec), 10)))
        threshold = policy.cost_per_share_round_trip + policy.uncertainty_buffer_per_share
        if pred <= threshold:
            abstentions += 1
            continue

        t_in = obs.ts_ns + policy.l_entry_ns
        in_ev, in_hint, in_reason = _as_of_quote(
            session_events, in_hint, t_in, policy.max_quote_age_ns, policy.feed_delay_ns,
        )
        if in_ev is None:
            abstentions += 1
            quality_notes.append(f'entry missed at {obs.ts_ns}: {in_reason}')
            continue

        cap_qty = int(math.floor(float(Decimal(in_ev.ask_size) * policy.max_participation)))
        qty = min(policy.quantity, cap_qty)
        if qty <= 0:
            abstentions += 1
            continue
        if qty < policy.quantity:
            partial_fills += 1

        entry_notional = Decimal(qty) * in_ev.ask
        required_cash = entry_notional + policy.commission_per_order * 2
        if required_cash > settled_cash:
            settlement_blocked += 1
            continue

        order_attempts += 1
        settled_cash -= (entry_notional + policy.commission_per_order)
        t_report = t_in + policy.l_response_ns
        t_exit_arrival = t_report + policy.horizon_ns + policy.l_exit_ns
        # Enforce EOD exit before session end.
        if t_exit_arrival > grid_end_ns:
            t_exit_arrival = grid_end_ns
        out_ev, out_hint, out_reason = _as_of_quote(
            session_events, out_hint, t_exit_arrival, policy.max_quote_age_ns, policy.feed_delay_ns,
        )
        if out_ev is None:
            # Post-entry outage/missing exit quote leaves bounded outcome uncertain; never drop it!
            unbounded = True
            quality_notes.append(f'post-entry exit unbounded at {t_exit_arrival}: {out_reason}')
            busy_until_ns = grid_end_ns + 1
            break

        exit_notional = Decimal(qty) * out_ev.bid
        # Proceeds go into unsettled T+1 proceeds, NEVER available for same-day reuse.
        unsettled_proceeds += (exit_notional - policy.commission_per_order)
        gross_pnl += (exit_notional - entry_notional)
        variable_cost += policy.commission_per_order * 2
        completed_round_trips += 1
        busy_until_ns = t_exit_arrival + ONE_SECOND_NS

    return {
        'session': session,
        'opportunities': opportunities,
        'abstentions': abstentions,
        'settlement_blocked_entries': settlement_blocked,
        'order_attempts': order_attempts,
        'partial_fills': partial_fills,
        'completed_round_trips': completed_round_trips,
        'gross_pnl': gross_pnl,
        'variable_cost': variable_cost,
        'net_pnl_before_recurring': gross_pnl - variable_cost,
        'ending_settled_cash': settled_cash,
        'ending_unsettled_proceeds': unsettled_proceeds,
        'outcome_bounded': not unbounded,
        'quality_notes': '; '.join(quality_notes),
    }


def sensitivity_matrix(events, *, session, grid_start_ns, grid_end_ns, model, scaler, base_policy):
    """Run frozen model across the 12-cell paired execution-latency x feed-delay stress grid."""
    cells = []
    for exec_ms in SENSITIVITY_EXEC_MS:
        for feed_ms in SENSITIVITY_FEED_MS:
            exec_ns = exec_ms * 1_000_000
            feed_ns = feed_ms * 1_000_000
            stressed = ReplayPolicy(
                quantity=base_policy.quantity,
                initial_settled_cash=base_policy.initial_settled_cash,
                cost_per_share_round_trip=base_policy.cost_per_share_round_trip,
                commission_per_order=base_policy.commission_per_order,
                uncertainty_buffer_per_share=base_policy.uncertainty_buffer_per_share,
                max_participation=base_policy.max_participation,
                l_entry_ns=exec_ns,
                l_response_ns=base_policy.l_response_ns,
                horizon_ns=base_policy.horizon_ns,
                l_exit_ns=exec_ns,
                max_quote_age_ns=base_policy.max_quote_age_ns,
                feed_delay_ns=feed_ns,
                end_entry_cutoff_ns=base_policy.end_entry_cutoff_ns,
            )
            res = replay_session(
                events, session=session, grid_start_ns=grid_start_ns, grid_end_ns=grid_end_ns,
                model=model, scaler=scaler, policy=stressed,
            )
            cells.append({
                'exec_delay_ms': exec_ms,
                'feed_delay_ms': feed_ms,
                'round_trips': res['completed_round_trips'],
                'net_pnl_before_recurring': res['net_pnl_before_recurring'],
                'outcome_bounded': res['outcome_bounded'],
            })
    return tuple(cells)
