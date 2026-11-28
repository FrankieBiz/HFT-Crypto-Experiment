"""Chronological walk-forward, paired block resampling, CPCV, PSR, DSR, and PBO diagnostics.

All diagnostics here are selection-instability and overfitting tools on development/
validation data. They never substitute for a chronological sealed holdout release.
"""

from dataclasses import asdict, replace
from decimal import Decimal
import hashlib
from itertools import combinations
import math
import random

from .backtest import simulate
from .evaluation import RESET, _validated_protocol, digest, identities
from .serde import InputError, fixed_decimal, whole

ZERO = Decimal(0)
ONE = Decimal(1)
MAX_FOLDS = 128
MAX_SAMPLES = 10000
MAX_PATH_STEPS = 5000000


def _bounded(value, name, minimum, maximum):
    result = whole(value, name, minimum=minimum)
    if result > maximum:
        raise InputError(f'{name}: maximum is {maximum}')
    return result


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p):
    """Acklam-style inverse standard normal CDF via bisection (exact to 1e-12, zero deps)."""
    if not 0.0 < p < 1.0:
        raise InputError('probability must lie strictly inside (0, 1)')
    lo, hi = -10.0, 10.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if _norm_cdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


@fixed_decimal
def net_daily_returns(equity_curve, initial_cash):
    """Close NAV changes including first-day execution costs against initial cash."""
    previous = initial_cash
    if not isinstance(previous, Decimal) or not previous.is_finite() or previous <= 0:
        raise InputError('initial cash must be a finite positive Decimal')
    result = []
    for mark in equity_curve:
        nav = mark['nav']
        if not isinstance(nav, Decimal) or not nav.is_finite() or nav <= 0:
            raise InputError('equity marks must be finite positive Decimals')
        result.append(nav / previous - ONE)
        previous = nav
    if not result:
        raise InputError('nonempty equity curve required')
    return tuple(result)


@fixed_decimal
def path_metrics(returns):
    """Compounded return and closing-mark drawdown, with the initial unit NAV peak."""
    nav = peak = ONE
    maximum = ZERO
    if not returns:
        raise InputError('nonempty return path required')
    for value in returns:
        if not isinstance(value, Decimal) or not value.is_finite() or value < -ONE:
            raise InputError('return path requires finite Decimals >= -1')
        nav *= ONE + value
        peak = max(peak, nav)
        maximum = max(maximum, (peak - nav) / peak)
    return {'total_return': nav - ONE, 'maximum_drawdown': maximum}


def _percentiles(values):
    ordered = sorted(values)
    result = {}
    for name, numerator in (('p05', 5), ('p50', 50), ('p95', 95)):
        position = Decimal(len(ordered) - 1) * numerator / 100
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        result[name] = ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
    return result


@fixed_decimal
def paired_block_resampling(trend, buy_hold, *, block_size=20, samples=500,
                            seed=0, segment_lengths=None):
    """Noncircular moving blocks with identical sampled indices for both paths."""
    block_size = _bounded(block_size, 'block_size', 1, 100000)
    samples = _bounded(samples, 'samples', 1, MAX_SAMPLES)
    seed = _bounded(seed, 'seed', 0, 2**32 - 1)
    if len(trend) != len(buy_hold) or not trend:
        raise InputError('paired nonempty paths of equal length required')
    if samples * len(trend) > MAX_PATH_STEPS:
        raise InputError('resampling exceeds bounded path work')
    lengths = tuple(segment_lengths) if segment_lengths is not None else (len(trend),)
    if any(type(n) is not int or n < block_size for n in lengths) or sum(lengths) != len(trend):
        raise InputError('block size must fit each nonempty reset segment')
    observed = {'trend': path_metrics(trend), 'buy_hold': path_metrics(buy_hold)}
    starts, offset = [], 0
    for length in lengths:
        starts.extend(range(offset, offset + length - block_size + 1))
        offset += length
    generator = random.Random(seed)
    checksum = hashlib.sha256()
    values = {name: {metric: [] for metric in ('total_return', 'maximum_drawdown')}
              for name in ('trend', 'buy_hold', 'difference')}
    for _ in range(samples):
        indices = []
        while len(indices) < len(trend):
            start = starts[generator.randrange(len(starts))]
            indices.extend(range(start, start + min(block_size, len(trend) - len(indices))))
        for index in indices:
            checksum.update(index.to_bytes(8, 'big'))
        trend_metrics = path_metrics(tuple(trend[index] for index in indices))
        hold_metrics = path_metrics(tuple(buy_hold[index] for index in indices))
        for metric in trend_metrics:
            values['trend'][metric].append(trend_metrics[metric])
            values['buy_hold'][metric].append(hold_metrics[metric])
            values['difference'][metric].append(trend_metrics[metric] - hold_metrics[metric])
    return {
        'method': 'paired_noncircular_moving_block_bootstrap',
        'block_size': block_size, 'samples': samples, 'seed': seed,
        'sample_index_sha256': checksum.hexdigest(),
        'observed': observed,
        'observed_difference': {
            metric: observed['trend'][metric] - observed['buy_hold'][metric]
            for metric in ('total_return', 'maximum_drawdown')
        },
        'percentiles': {
            name: {metric: _percentiles(series) for metric, series in metrics.items()}
            for name, metrics in values.items()
        },
        'trend_outperforms_fraction': Decimal(
            sum(d > ZERO for d in values['difference']['total_return'])
        ) / Decimal(samples),
        'trend_lower_drawdown_fraction': Decimal(
            sum(d < ZERO for d in values['difference']['maximum_drawdown'])
        ) / Decimal(samples),
    }


def _sharpe_moments(returns):
    """Sample non-annualized Sharpe, skewness, and excess kurtosis for a return series."""
    xs = [float(r) for r in returns]
    n = len(xs)
    if n < 4:
        raise InputError('at least 4 return observations required for Sharpe moment inference')
    mean = sum(xs) / n
    diffs = [x - mean for x in xs]
    var = sum(d * d for d in diffs) / (n - 1)
    if var <= 0.0:
        return 0.0, 0.0, 3.0
    std = math.sqrt(var)
    sr = mean / std
    m3 = sum(d ** 3 for d in diffs) / n
    m4 = sum(d ** 4 for d in diffs) / n
    skew = m3 / (std ** 3)
    kurt = m4 / (std ** 4)
    return sr, skew, kurt


def probabilistic_sharpe_ratio(returns, benchmark_sr=0.0):
    """Bailey & Lopez de Prado Probabilistic Sharpe Ratio (PSR) accounting for skew/kurtosis."""
    sr, skew, kurt = _sharpe_moments(returns)
    n = len(returns)
    denom_sq = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2)
    if denom_sq <= 0.0:
        return {'sharpe': Decimal(str(round(sr, 8))), 'psr': Decimal(0),
                'skewness': Decimal(str(round(skew, 6))), 'kurtosis': Decimal(str(round(kurt, 6)))}
    z = (sr - benchmark_sr) * math.sqrt(n - 1) / math.sqrt(denom_sq)
    return {
        'sharpe': Decimal(str(round(sr, 8))),
        'annualized_sharpe_approx': Decimal(str(round(sr * math.sqrt(252.0), 6))),
        'psr': Decimal(str(round(_norm_cdf(z), 6))),
        'skewness': Decimal(str(round(skew, 6))),
        'kurtosis': Decimal(str(round(kurt, 6))),
    }


def deflated_sharpe_ratio(candidate_returns_list, selected_index):
    """Deflated Sharpe Ratio (DSR) adjusting for multi-trial variance under non-normality."""
    srs = [_sharpe_moments(r)[0] for r in candidate_returns_list]
    k = len(srs)
    if k < 2:
        return probabilistic_sharpe_ratio(candidate_returns_list[selected_index], 0.0)
    mean_sr = sum(srs) / k
    var_sr = sum((s - mean_sr) ** 2 for s in srs) / (k - 1)
    euler_gamma = 0.5772156649015329
    sr_std = math.sqrt(max(var_sr, 0.0))
    if sr_std == 0.0:
        sr0 = 0.0
    else:
        z1 = _norm_ppf(1.0 - 1.0 / k)
        z2 = _norm_ppf(1.0 - 1.0 / (k * math.e))
        sr0 = sr_std * ((1.0 - euler_gamma) * z1 + euler_gamma * z2)
    res = probabilistic_sharpe_ratio(candidate_returns_list[selected_index], benchmark_sr=sr0)
    res['deflated_benchmark_sr0'] = Decimal(str(round(sr0, 8)))
    res['dsr'] = res.pop('psr')
    res['trial_count'] = k
    return res


@fixed_decimal
def walk_forward_diagnostics(dataset, config, protocol, code_identity, *,
                             train_min_sessions=252, step_sessions=63,
                             multiplier=2, block_size=20, bootstrap_samples=500, seed=20261006):
    """Expanding chronological walk-forward folds strictly within development+validation."""
    protocol = _validated_protocol(protocol, dataset)
    _bounded(train_min_sessions, 'train_min_sessions', 2, 100000)
    _bounded(step_sessions, 'step_sessions', 5, 10000)
    if type(multiplier) is not int or multiplier not in (1, 2, 5):
        raise InputError('unknown cost multiplier')
    bars = tuple(b for b in dataset.bars if b.session <= protocol.validation_end)
    sessions = [b.session for b in bars]
    if protocol.development_start not in sessions:
        raise InputError('development start missing in dataset')
    dev_idx = sessions.index(protocol.development_start)
    embargo = protocol.embargo_sessions
    folds = []
    oos_trend_returns, oos_hold_returns = [], []
    segment_lengths = []

    cursor = dev_idx + train_min_sessions
    while cursor + embargo + step_sessions <= len(bars) and len(folds) < MAX_FOLDS:
        train_end_idx = cursor - 1
        test_start_idx = cursor + embargo
        test_end_idx = min(test_start_idx + step_sessions - 1, len(bars) - 1)
        if test_end_idx - test_start_idx < 1:
            break
        train_bars = bars[:train_end_idx + 1]
        best_lb, best_ret = None, None
        for lb in protocol.candidate_lookbacks:
            cand_cfg = replace(config, lookback=lb)
            res = simulate(train_bars, cand_cfg, protocol.development_start, 'trend', multiplier)
            ret = res['total_return']
            if best_ret is None or ret > best_ret or (ret == best_ret and lb < best_lb):
                best_lb, best_ret = lb, ret
        test_bars = bars[:test_end_idx + 1]
        oos_trend = simulate(test_bars, replace(config, lookback=best_lb),
                             sessions[test_start_idx], 'trend', multiplier)
        oos_hold = simulate(test_bars, replace(config, lookback=best_lb),
                            sessions[test_start_idx], 'buy_hold', multiplier)
        t_rets = net_daily_returns(oos_trend['equity_curve'], config.initial_cash)
        h_rets = net_daily_returns(oos_hold['equity_curve'], config.initial_cash)
        oos_trend_returns.extend(t_rets)
        oos_hold_returns.extend(h_rets)
        segment_lengths.append(len(t_rets))
        folds.append({
            'fold': len(folds) + 1,
            'train_end': sessions[train_end_idx],
            'test_start': sessions[test_start_idx],
            'test_end': sessions[test_end_idx],
            'selected_lookback': best_lb,
            'train_return': best_ret,
            'oos_trend_return': oos_trend['total_return'],
            'oos_trend_drawdown': oos_trend['maximum_drawdown'],
            'oos_buy_hold_return': oos_hold['total_return'],
            'oos_buy_hold_drawdown': oos_hold['maximum_drawdown'],
        })
        cursor = test_end_idx + 1

    if not folds:
        raise InputError('insufficient pre-holdout sessions for expanding walk-forward folds')

    bootstrap = None
    if all(length >= block_size for length in segment_lengths):
        bootstrap = paired_block_resampling(
            tuple(oos_trend_returns), tuple(oos_hold_returns),
            block_size=block_size, samples=bootstrap_samples, seed=seed,
            segment_lengths=segment_lengths,
        )
    return {
        'schema_version': 1,
        'mode': 'offline_walk_forward_diagnostic',
        'diagnostic_only': True,
        'strategy_validation': 'unproven',
        'identities': identities(dataset, config, protocol, code_identity),
        'cost_multiplier': multiplier,
        'embargo_sessions': embargo,
        'fold_count': len(folds),
        'folds': folds,
        'combined_oos_metrics': {
            'trend': path_metrics(tuple(oos_trend_returns)),
            'buy_hold': path_metrics(tuple(oos_hold_returns)),
        },
        'paired_block_resampling': bootstrap,
        'caveat': ('Expanding walk-forward uses pre-holdout sessions only; it tests stability '
                   'across historical regimes and cannot replace sealed holdout testing.'),
    }


@fixed_decimal
def cpcv_evaluate(dataset, config, protocol, code_identity, *,
                  n_groups=6, k_test=2, purge_sessions=2, embargo_sessions=None,
                  multiplier=2):
    """Combinatorial Purged Cross-Validation (CPCV) + PSR + DSR + PBO on dev+validation data.

    Divides pre-holdout evaluation sessions into `n_groups` contiguous blocks and evaluates
    every C(n_groups, k_test) split with label-horizon purging and post-test embargoing.
    Strictly an overfitting firewall diagnostic; never substitutes for sealed holdout.
    """
    protocol = _validated_protocol(protocol, dataset)
    _bounded(n_groups, 'n_groups', 4, 10)
    _bounded(k_test, 'k_test', 1, n_groups // 2)
    _bounded(purge_sessions, 'purge_sessions', 0, 60)
    embargo = protocol.embargo_sessions if embargo_sessions is None else _bounded(embargo_sessions, 'embargo_sessions', 0, 60)

    bars = tuple(b for b in dataset.bars if b.session <= protocol.validation_end)
    sessions = [b.session for b in bars]
    eval_start_idx = sessions.index(protocol.development_start)
    eval_indices = list(range(eval_start_idx, len(bars)))
    if len(eval_indices) < n_groups * 10:
        raise InputError('insufficient pre-holdout sessions for CPCV blocks')

    # Partition eval_indices into n_groups contiguous blocks.
    block_len = len(eval_indices) // n_groups
    groups = []
    pos = 0
    for g in range(n_groups):
        end = pos + block_len + (1 if g < len(eval_indices) % n_groups else 0)
        groups.append(eval_indices[pos:end])
        pos = end

    # Precompute daily net return series per candidate lookback on the evaluation window.
    cand_returns = {}
    for lb in protocol.candidate_lookbacks:
        sim = simulate(bars, replace(config, lookback=lb), protocol.development_start, 'trend', multiplier)
        rets = net_daily_returns(sim['equity_curve'], config.initial_cash)
        cand_returns[lb] = {eval_indices[i]: rets[i] for i in range(len(eval_indices))}

    splits = list(combinations(range(n_groups), k_test))
    is_best_oos_ranks = []
    logits = []
    split_summaries = []

    for split_id, test_group_ids in enumerate(splits):
        test_set = set()
        purged_set = set()
        embargoed_set = set()
        for gid in test_group_ids:
            g_idx = groups[gid]
            test_set.update(g_idx)
            first_i, last_i = g_idx[0], g_idx[-1]
            # Purge training observations immediately preceding a test block boundary.
            for idx in range(max(eval_start_idx, first_i - purge_sessions), first_i):
                purged_set.add(idx)
            # Embargo training observations immediately following a test block boundary.
            for idx in range(last_i + 1, min(len(bars), last_i + 1 + embargo)):
                embargoed_set.add(idx)
        train_indices = [idx for idx in eval_indices
                         if idx not in test_set and idx not in purged_set and idx not in embargoed_set]
        test_indices = sorted(test_set)
        if not train_indices or not test_indices:
            raise InputError('CPCV purge/embargo left an empty train or test split')

        is_scores = {}
        oos_scores = {}
        for lb in protocol.candidate_lookbacks:
            is_r = [cand_returns[lb][i] for i in train_indices]
            oos_r = [cand_returns[lb][i] for i in test_indices]
            is_scores[lb] = _sharpe_moments(is_r)[0]
            oos_scores[lb] = _sharpe_moments(oos_r)[0]

        best_is_lb = max(protocol.candidate_lookbacks, key=lambda lb: (is_scores[lb], -lb))
        ranked_oos = sorted(protocol.candidate_lookbacks, key=lambda lb: (oos_scores[lb], -lb))
        rank_pos = ranked_oos.index(best_is_lb) + 1  # 1 .. N
        rel_rank = rank_pos / (len(protocol.candidate_lookbacks) + 1.0)
        logit = math.log(rel_rank / (1.0 - rel_rank))
        logits.append(logit)
        is_best_oos_ranks.append(rel_rank)
        split_summaries.append({
            'split': split_id + 1,
            'test_groups': list(test_group_ids),
            'train_count': len(train_indices),
            'test_count': len(test_indices),
            'purged_count': len(purged_set),
            'embargoed_count': len(embargoed_set),
            'selected_lookback': best_is_lb,
            'is_sharpe': Decimal(str(round(is_scores[best_is_lb], 6))),
            'oos_sharpe': Decimal(str(round(oos_scores[best_is_lb], 6))),
            'oos_relative_rank': Decimal(str(round(rel_rank, 6))),
        })

    pbo = Decimal(sum(l <= 0.0 for l in logits)) / Decimal(len(logits))
    cand_lists = [[cand_returns[lb][i] for i in eval_indices] for lb in protocol.candidate_lookbacks]
    # Pick candidate with highest full pre-holdout Sharpe to compute DSR across candidate trials.
    best_idx = max(range(len(protocol.candidate_lookbacks)),
                   key=lambda i: _sharpe_moments(cand_lists[i])[0])
    dsr = deflated_sharpe_ratio(cand_lists, best_idx)
    dsr['best_candidate_lookback'] = protocol.candidate_lookbacks[best_idx]

    return {
        'schema_version': 1,
        'mode': 'offline_cpcv_diagnostic',
        'diagnostic_only': True,
        'strategy_validation': 'unproven',
        'identities': identities(dataset, config, protocol, code_identity),
        'n_groups': n_groups,
        'k_test': k_test,
        'split_count': len(splits),
        'purge_sessions': purge_sessions,
        'embargo_sessions': embargo,
        'cost_multiplier': multiplier,
        'pbo': pbo,
        'deflated_sharpe': dsr,
        'splits': split_summaries,
        'caveat': ('CPCV, PBO, and DSR quantify in-sample selection overfitting on dev+validation '
                   'sessions; PBO <= 0.05 is a diagnostic filter, never a guarantee of future profit '
                   'or replacement for a sealed chronological holdout.'),
    }
