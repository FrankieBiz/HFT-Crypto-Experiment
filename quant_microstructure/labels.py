"""Delayed executable bid/ask labels and strict partition-boundary purging."""

from dataclasses import dataclass

from quant_core.serde import whole
from .features import ONE_SECOND_NS


@dataclass(frozen=True)
class LabeledExample:
    session: str
    decision_ts_ns: int
    label_end_ns: int
    entry_ask: float | None
    exit_bid: float | None
    executable_target: float | None
    outcome_bounded: bool
    reason: str
    features: dict[str, float] | None


def _as_of_quote(events, idx_hint, query_ns, max_quote_age_ns, feed_delay_ns):
    """Find latest valid quote with ts_recv + delay < query_ns without forward-filling gaps."""
    n = len(events)
    while idx_hint < n and events[idx_hint].ts_recv_ns + feed_delay_ns < query_ns:
        idx_hint += 1
    pos = idx_hint - 1
    if pos < 0:
        return None, idx_hint, 'NO_QUOTE_YET'
    ev = events[pos]
    if ev.status != 'ok':
        return None, idx_hint, 'STREAM_GAP_OR_HALT'
    if query_ns - (ev.ts_recv_ns + feed_delay_ns) > max_quote_age_ns:
        return None, idx_hint, 'STALE_QUOTE'
    return ev, idx_hint, 'OK'


def compute_executable_labels(observations, events, *, session, l_entry_ns,
                              l_response_ns, horizon_ns, l_exit_ns,
                              max_quote_age_ns=5 * ONE_SECOND_NS, feed_delay_ns=0):
    """Compute delayed executable target: bid(t + L_in + L_resp + h + L_out) - ask(t + L_in)."""
    for val, name in ((l_entry_ns, 'l_entry_ns'), (l_response_ns, 'l_response_ns'),
                      (horizon_ns, 'horizon_ns'), (l_exit_ns, 'l_exit_ns')):
        whole(val, name, minimum=0, maximum=3600 * ONE_SECOND_NS)
    session_events = [e for e in events if e.session == session]
    in_hint = 0
    out_hint = 0
    labeled = []
    for obs in observations:
        if obs.session != session:
            continue
        t_in = obs.ts_ns + l_entry_ns
        t_out = t_in + l_response_ns + horizon_ns + l_exit_ns
        if not obs.valid or obs.features is None:
            labeled.append(LabeledExample(session, obs.ts_ns, t_out, None, None, None, False, obs.reason, None))
            continue
        in_ev, in_hint, in_reason = _as_of_quote(session_events, in_hint, t_in, max_quote_age_ns, feed_delay_ns)
        out_ev, out_hint, out_reason = _as_of_quote(session_events, out_hint, t_out, max_quote_age_ns, feed_delay_ns)
        if in_ev is None:
            labeled.append(LabeledExample(session, obs.ts_ns, t_out, None, None, None, False, f'ENTRY_{in_reason}', obs.features))
            continue
        if out_ev is None:
            labeled.append(LabeledExample(session, obs.ts_ns, t_out, float(in_ev.ask), None, None, False, f'EXIT_{out_reason}', obs.features))
            continue
        entry_ask = float(in_ev.ask)
        exit_bid = float(out_ev.bid)
        labeled.append(LabeledExample(
            session=session, decision_ts_ns=obs.ts_ns, label_end_ns=t_out,
            entry_ask=entry_ask, exit_bid=exit_bid,
            executable_target=exit_bid - entry_ask,
            outcome_bounded=True, reason='OK', features=obs.features,
        ))
    return tuple(labeled)


def purge_partition(examples, *, partition_start_ns, partition_end_ns):
    """Exclude any training/eval example whose executable exit crosses the partition end."""
    return tuple(ex for ex in examples
                 if partition_start_ns <= ex.decision_ts_ns and ex.label_end_ns <= partition_end_ns)
