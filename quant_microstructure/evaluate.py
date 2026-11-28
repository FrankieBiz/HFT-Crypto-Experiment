"""G1/G2 6-candidate chronological order-flow evaluation and G3 bridge."""

from decimal import Decimal

from quant_core.serde import InputError, fixed_decimal
from .features import FEATURES_A, FEATURES_B, ONE_SECOND_NS, build_grid_observations, fit_scaler, transform_features
from .labels import compute_executable_labels, purge_partition
from .model import fit_ridge
from .replay import ReplayPolicy, replay_session, sensitivity_matrix

HORIZONS_SECONDS = (1, 10, 60)
FEATURE_SETS = (('A', FEATURES_A), ('B', FEATURES_B))


def _session_bounds(events, session, start_offset_ns=0, end_trim_ns=0):
    s_events = [e for e in events if e.session == session]
    if not s_events:
        raise InputError(f'missing events for session {session}')
    first_sec = ((s_events[0].ts_recv_ns // ONE_SECOND_NS) + 2) * ONE_SECOND_NS + start_offset_ns
    last_sec = ((s_events[-1].ts_recv_ns // ONE_SECOND_NS) - 1) * ONE_SECOND_NS - end_trim_ns
    if last_sec <= first_sec:
        raise InputError(f'session {session} too short for grid bounds')
    return first_sec, last_sec


@fixed_decimal
def evaluate_six_models(events, *, dev_sessions, val_sessions, test_sessions=(),
                        base_policy_params, l2_penalty=1.0,
                        open_sealed_test=False):
    """Fit 6 Ridge candidates on dev, pick at most 1 on validation, optionally open sealed test once."""
    if not dev_sessions or not val_sessions:
        raise InputError('development and validation sessions are required')
    if set(dev_sessions) & set(val_sessions) or set(dev_sessions) & set(test_sessions) or set(val_sessions) & set(test_sessions):
        raise InputError('dev, validation, and test sessions must be disjoint')
    if max(dev_sessions) >= min(val_sessions):
        raise InputError('validation sessions must follow development sessions chronologically')
    if test_sessions and max(val_sessions) >= min(test_sessions):
        raise InputError('sealed test sessions must follow validation sessions chronologically')

    l_entry = base_policy_params['l_entry_ns']
    l_resp = base_policy_params['l_response_ns']
    l_exit = base_policy_params['l_exit_ns']
    feed_delay = base_policy_params.get('feed_delay_ns', 0)
    max_age = base_policy_params.get('max_quote_age_ns', 5 * ONE_SECOND_NS)

    # Build grid observations per session once.
    obs_by_session = {}
    bounds_by_session = {}
    for session in (*dev_sessions, *val_sessions, *test_sessions):
        g_start, g_end = _session_bounds(events, session)
        bounds_by_session[session] = (g_start, g_end)
        obs_by_session[session] = build_grid_observations(
            events, session=session, grid_start_ns=g_start, grid_end_ns=g_end,
            max_quote_age_ns=max_age, feed_delay_ns=feed_delay,
        )

    candidates = []
    for horizon_s in HORIZONS_SECONDS:
        horizon_ns = horizon_s * ONE_SECOND_NS
        # Compute purged development training examples for this horizon.
        dev_examples = []
        for s in dev_sessions:
            g_start, g_end = bounds_by_session[s]
            raw_ex = compute_executable_labels(
                obs_by_session[s], events, session=s,
                l_entry_ns=l_entry, l_response_ns=l_resp, horizon_ns=horizon_ns, l_exit_ns=l_exit,
                max_quote_age_ns=max_age, feed_delay_ns=feed_delay,
            )
            dev_examples.extend(purge_partition(raw_ex, partition_start_ns=g_start, partition_end_ns=g_end))

        for feat_name, feat_keys in FEATURE_SETS:
            # Fit scaler ONLY on development observations.
            dev_obs = [obs for s in dev_sessions for obs in obs_by_session[s]]
            scaler = fit_scaler(dev_obs, feat_keys)
            # Match features & bounded targets cleanly via ts_ns.
            obs_lookup = {(obs.session, obs.ts_ns): obs for obs in dev_obs}
            X, y = [], []
            for ex in dev_examples:
                if not ex.outcome_bounded or ex.executable_target is None:
                    continue
                obs = obs_lookup.get((ex.session, ex.decision_ts_ns))
                vec = transform_features(obs, feat_keys, scaler) if obs is not None else None
                if vec is not None:
                    X.append(vec)
                    y.append(ex.executable_target)
            if not X:
                raise InputError(f'no bounded training labels for candidate {feat_name}_{horizon_s}s')
            model = fit_ridge(X, y, feature_keys=feat_keys, l2_penalty=l2_penalty)
            policy = ReplayPolicy(horizon_ns=horizon_ns, **base_policy_params)

            val_daily = []
            for s in val_sessions:
                g_start, g_end = bounds_by_session[s]
                res = replay_session(
                    events, session=s, grid_start_ns=g_start, grid_end_ns=g_end,
                    model=model, scaler=scaler, policy=policy,
                )
                val_daily.append(res)
            val_mean = sum((d['net_pnl_before_recurring'] for d in val_daily), Decimal(0)) / Decimal(len(val_daily))
            candidates.append({
                'candidate_id': f'{feat_name}_{horizon_s}s',
                'feature_set': feat_name,
                'horizon_seconds': horizon_s,
                'train_examples': len(X),
                'validation_mean_daily_net': val_mean,
                'validation_days': val_daily,
                '_model': model,
                '_scaler': scaler,
                '_policy': policy,
            })

    # Selection: highest validation mean; tie-break A before B, then longer horizon.
    winner = max(
        candidates,
        key=lambda c: (c['validation_mean_daily_net'], 1 if c['feature_set'] == 'A' else 0, c['horizon_seconds']),
    )
    selected_id = winner['candidate_id'] if winner['validation_mean_daily_net'] > 0 else None

    sealed_result = None
    sensitivity = None
    if selected_id is not None and open_sealed_test and test_sessions:
        test_daily = []
        for s in test_sessions:
            g_start, g_end = bounds_by_session[s]
            test_daily.append(replay_session(
                events, session=s, grid_start_ns=g_start, grid_end_ns=g_end,
                model=winner['_model'], scaler=winner['_scaler'], policy=winner['_policy'],
            ))
        sens_session = test_sessions[0]
        g_start, g_end = bounds_by_session[sens_session]
        sensitivity = sensitivity_matrix(
            events, session=sens_session, grid_start_ns=g_start, grid_end_ns=g_end,
            model=winner['_model'], scaler=winner['_scaler'], base_policy=winner['_policy'],
        )
        sealed_result = {
            'candidate_id': selected_id,
            'test_days': test_daily,
            'test_mean_daily_net': sum((d['net_pnl_before_recurring'] for d in test_daily), Decimal(0)) / Decimal(len(test_daily)),
        }

    # Strip internal solver objects before returning canonical JSON-serializable report.
    clean_candidates = [
        {k: v for k, v in item.items() if not k.startswith('_')}
        for item in candidates
    ]
    return {
        'schema_version': 1,
        'mode': 'offline_microstructure_six_model_evaluation',
        'strategy_validation': 'unproven',
        'flow_semantics': obs_by_session[dev_sessions[0]][0].flow_label,
        'selected_candidate': selected_id,
        'family_rejected': selected_id is None,
        'candidates': clean_candidates,
        'sealed_test': sealed_result,
        'latency_feed_sensitivity_12_cell': sensitivity,
    }
