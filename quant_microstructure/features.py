"""Strict causal order-flow features (ts_recv < t) and training-only scaling."""

from dataclasses import dataclass
from math import sqrt

from quant_core.serde import InputError, whole

ONE_SECOND_NS = 1_000_000_000
FEATURES_A = ('imbalance', 'spread', 'ret_1s')
FEATURES_B = ('imbalance', 'spread', 'ret_1s', 'ofi_1s')


@dataclass(frozen=True)
class Observation:
    session: str
    ts_ns: int
    valid: bool
    reason: str
    bid: float | None
    ask: float | None
    bid_size: int
    ask_size: int
    microprice: float | None
    flow_label: str
    features: dict[str, float] | None


def _ofi_increment(prev_ev, cur_ev):
    """Cont-Kukanov-Stoikov best-quote order-flow imbalance increment."""
    b_cur, b_prev = cur_ev.bid_size, prev_ev.bid_size
    a_cur, a_prev = cur_ev.ask_size, prev_ev.ask_size
    bid_part = (b_cur if cur_ev.bid >= prev_ev.bid else 0) - (b_prev if cur_ev.bid <= prev_ev.bid else 0)
    ask_part = -(a_cur if cur_ev.ask <= prev_ev.ask else 0) + (a_prev if cur_ev.ask >= prev_ev.ask else 0)
    return float(bid_part + ask_part)


def flow_semantics(feed_scope):
    if feed_scope in ('consolidated_sip_proxy', 'single_venue_iex'):
        return 'quote_flow_proxy'
    return 'exchange_queue_flow'


def build_grid_observations(events, *, session, grid_start_ns, grid_end_ns,
                            step_ns=ONE_SECOND_NS, max_quote_age_ns=5 * ONE_SECOND_NS,
                            feed_delay_ns=0):
    """Compute strictly causal features on a deterministic UTC grid (ts_recv + delay < t)."""
    whole(grid_start_ns, 'grid_start_ns', minimum=0, maximum=10**19)
    whole(grid_end_ns, 'grid_end_ns', minimum=grid_start_ns, maximum=10**19)
    whole(step_ns, 'step_ns', minimum=1_000_000, maximum=60 * ONE_SECOND_NS)
    whole(max_quote_age_ns, 'max_quote_age_ns', minimum=1, maximum=3600 * ONE_SECOND_NS)
    whole(feed_delay_ns, 'feed_delay_ns', minimum=0, maximum=60 * ONE_SECOND_NS)

    session_events = [e for e in events if e.session == session]
    if not session_events:
        raise InputError(f'no quote events for session {session}')
    flow_label = flow_semantics(session_events[0].feed_scope)

    observations = []
    idx = 0
    n = len(session_events)
    last_ok = None
    prev_ok = None
    broken_stream = True
    # Track recent OK events for [t - 1s, t) OFI window and trailing 1s mid lookup.
    recent_ok = []
    ofi_pairs = []  # (avail_ns, increment, mean_depth_pair)

    for t_ns in range(grid_start_ns, grid_end_ns + 1, step_ns):
        # Strictly causal: only events available strictly BEFORE t_ns enter state at t_ns.
        while idx < n and session_events[idx].ts_recv_ns + feed_delay_ns < t_ns:
            ev = session_events[idx]
            avail_ns = ev.ts_recv_ns + feed_delay_ns
            idx += 1
            if ev.status != 'ok':
                broken_stream = True
                prev_ok = None
                last_ok = None
                recent_ok.clear()
                ofi_pairs.clear()
                continue
            if broken_stream:
                broken_stream = False
                prev_ok = None
            else:
                prev_ok = last_ok
            last_ok = ev
            recent_ok.append((avail_ns, ev))
            if prev_ok is not None:
                mean_d = 0.5 * (ev.bid_size + ev.ask_size)
                ofi_pairs.append((avail_ns, _ofi_increment(prev_ok, ev), mean_d))

        # Prune OFI events strictly older than t_ns - 1s; keep recent_ok up to max_quote_age + 2s.
        win_start = t_ns - ONE_SECOND_NS
        while ofi_pairs and ofi_pairs[0][0] < win_start:
            ofi_pairs.pop(0)
        keep_floor = t_ns - max_quote_age_ns - ONE_SECOND_NS
        while len(recent_ok) > 1 and recent_ok[1][0] < keep_floor:
            recent_ok.pop(0)

        if broken_stream or last_ok is None:
            observations.append(Observation(session, t_ns, False, 'MISSING_OR_GAP', None, None, 0, 0, None, flow_label, None))
            continue
        last_avail = last_ok.ts_recv_ns + feed_delay_ns
        if t_ns - last_avail > max_quote_age_ns:
            observations.append(Observation(session, t_ns, False, 'STALE_QUOTE', None, None, 0, 0, None, flow_label, None))
            continue
        denom = last_ok.bid_size + last_ok.ask_size
        if denom <= 0:
            observations.append(Observation(session, t_ns, False, 'ZERO_DEPTH', None, None, 0, 0, None, flow_label, None))
            continue

        # Find causal quote strictly before t_ns - 1s for trailing 1s mid return.
        mid_now = 0.5 * (float(last_ok.bid) + float(last_ok.ask))
        prev_second_ev = None
        for avail_ns, ev in reversed(recent_ok):
            if avail_ns < win_start:
                if win_start - avail_ns <= max_quote_age_ns:
                    prev_second_ev = ev
                break
        if prev_second_ev is None:
            observations.append(Observation(session, t_ns, False, 'MISSING_TRAILING_MID', None, None, 0, 0, None, flow_label, None))
            continue

        mid_prev = 0.5 * (float(prev_second_ev.bid) + float(prev_second_ev.ask))
        ret_1s = mid_now / mid_prev - 1.0
        bid_f, ask_f = float(last_ok.bid), float(last_ok.ask)
        imb = (last_ok.bid_size - last_ok.ask_size) / float(denom)
        spread = ask_f - bid_f
        micro = (bid_f * last_ok.ask_size + ask_f * last_ok.bid_size) / float(denom)

        if not ofi_pairs:
            ofi_1s = 0.0
        else:
            sum_inc = sum(item[1] for item in ofi_pairs)
            mean_depth = sum(item[2] for item in ofi_pairs) / len(ofi_pairs)
            if mean_depth <= 0.0:
                observations.append(Observation(session, t_ns, False, 'ZERO_OFI_DEPTH', None, None, 0, 0, None, flow_label, None))
                continue
            ofi_1s = sum_inc / mean_depth

        observations.append(Observation(
            session=session, ts_ns=t_ns, valid=True, reason='OK',
            bid=bid_f, ask=ask_f, bid_size=last_ok.bid_size, ask_size=last_ok.ask_size,
            microprice=micro, flow_label=flow_label,
            features={'imbalance': imb, 'spread': spread, 'ret_1s': ret_1s, 'ofi_1s': ofi_1s},
        ))
    return tuple(observations)


def fit_scaler(observations, feature_keys):
    """Compute training-only mean and standard deviation; constant features scale to 0."""
    valid_rows = [obs.features for obs in observations if obs.valid and obs.features is not None]
    if not valid_rows:
        raise InputError('cannot fit scaler without valid training observations')
    stats = {}
    n = len(valid_rows)
    for key in feature_keys:
        vals = [row[key] for row in valid_rows]
        mean = sum(vals) / n
        var = sum((v - mean) ** 2 for v in vals) / n
        std = sqrt(var)
        stats[key] = (mean, std)
    return stats


def transform_features(obs, feature_keys, scaler):
    if not obs.valid or obs.features is None:
        return None
    vec = []
    for key in feature_keys:
        mean, std = scaler[key]
        val = obs.features[key]
        vec.append(0.0 if std <= 1e-15 else (val - mean) / std)
    return tuple(vec)
