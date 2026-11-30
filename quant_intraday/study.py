"""Chronological study with registered inputs, fixed stress, and single release."""

from contextlib import contextmanager
import hashlib
import random
import sqlite3
from statistics import median

from quant_common.artifacts import source_identity
from quant_common.serde import InputError, canonical_json
from .data import read_quotes
from .replay import BASE, SCENARIOS, replay

EXPLORED_SESSIONS = frozenset({'2026-11-25', '2026-11-27'})

def lower_bound(values, block, samples=10000):
    generator = random.Random(20261129)
    length = len(values)
    results = []
    for _ in range(samples):
        sample = []
        while len(sample) < length:
            start = generator.randrange(length - block + 1)
            sample.extend(values[start:start + block])
        results.append(sum(sample[:length]) / length)
    return sorted(results)[samples // 20]


def summarize(days, intervals=False):
    trips = [day.get('round_trips', 0) for day in days]
    net = [day.get('net_pnl') for day in days]
    complete = all(value is not None for value in net)
    attempts = sum(day.get('entry_attempts', 0) for day in days)
    filled = sum(order.get('status') == 'filled' for day in days for order in day.get('orders', []))
    orders = sum(len(day.get('orders', [])) for day in days)
    trade_rate = median(trips)
    sorted_trips = sorted(trips)
    cumulative = peak = drawdown = 0
    if complete:
        for value in net:
            cumulative += value
            peak = max(peak, cumulative)
            drawdown = max(drawdown, peak - cumulative)
    bounds = {str(block): lower_bound(net, block) for block in (1, 5, 10)} if intervals and complete else {}
    return {'sessions': len(days), 'net': sum(net) if complete else None,
            'worst_day': min(net) if complete else None, 'max_drawdown': drawdown if complete else None,
            'entry_attempts': attempts, 'round_trips': sum(trips), 'filled_legs': filled,
            'median_round_trips': trade_rate, 'frequency_target_met': 5 <= trade_rate <= 20,
            'round_trips_p10': sorted_trips[(len(trips) - 1) // 10],
            'round_trips_p90': sorted_trips[9 * (len(trips) - 1) // 10],
            'fill_rate': filled / orders if orders else 0, 'no_trade_sessions': trips.count(0),
            'net_per_round_trip': sum(net) / sum(trips) if complete and sum(trips) else None,
            'lower_95_mean_daily_pnl': bounds,
            'operational_failures': sum(bool(day.get('recovery_latched') or day.get('unresolved_exposure')
                                             or day.get('daily_loss_limit_breached') or day.get('skipped')) for day in days)}


def cohort(kind, sessions, part):
    if kind != 'historical' or len(sessions) != 120:
        raise InputError('a registered study requires 120 historical sessions')
    if any(session.day in EXPLORED_SESSIONS for session in sessions[40:]):
        raise InputError('previously observed November 2026 sessions are development-only')
    return {'development': sessions[:40], 'validation': sessions[40:60], 'sealed': sessions[60:]}[part]


@contextmanager
def registry(path):
    connection = sqlite3.connect(path, timeout=30)
    try:
        connection.execute('PRAGMA synchronous=FULL')
        connection.execute('''CREATE TABLE IF NOT EXISTS experiment (
                               singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                               identity TEXT NOT NULL, result TEXT)''')
        with connection:
            yield connection
    finally:
        connection.close()


def fingerprint(digest):
    identities = {package: source_identity(package=package) for package in ('quant_intraday', 'quant_common')}
    return hashlib.sha256(canonical_json([digest, identities]).encode()).hexdigest()


def freeze(kind, sessions, digest, database):
    selected = cohort(kind, sessions, 'sealed')
    with registry(database) as connection:
        connection.execute('BEGIN IMMEDIATE')
        row = connection.execute('SELECT identity FROM experiment').fetchone()
        identity = fingerprint(digest)
        if row is not None and row[0] != identity:
            raise InputError('registry already holds a different experiment')
        if row is None:
            connection.execute('INSERT INTO experiment VALUES (1, ?, NULL)', (identity,))
    return {'registered': True, 'sealed_from': selected[0].day, 'sealed_to': selected[-1].day,
            'identity': identity}


def evaluate(kind, policy, sessions, digest, database, part):
    selected = cohort(kind, sessions, part)
    with registry(database) as connection:
        connection.execute('BEGIN IMMEDIATE')
        row = connection.execute('SELECT identity, result FROM experiment').fetchone()
        if row is None or row[0] != fingerprint(digest):
            raise InputError('freeze this exact manifest and code before evaluation')
        if part == 'sealed' and row[1] is not None:
            for session in selected:
                for source in (session.iex, session.sip):
                    for _ in read_quotes(source, session.opening, session.closing):
                        pass
            return row[1]
        results = {}
        for scenario in SCENARIOS:
            days = replay(selected, policy, scenario)
            results[scenario.name] = {'summary': summarize(days, part == 'sealed' and scenario.name == 'base'),
                                      'days': days}
        report = {'cohort': part, 'manifest_sha256': digest, 'strategy': 'NVDA 15-second impulse/pullback',
                  'cash_benchmark_pnl': 0, 'scenarios': results}
        matched = replay(selected, policy, BASE, comparison=results['base']['days'])
        report['time_matched_diagnostic'] = {'summary': summarize(matched), 'days': matched,
                                             'method': 'Retrospective randomized half-hour entry timing'}
        if part == 'sealed':
            summaries = {name: item['summary'] for name, item in results.items()}
            base = summaries['base']
            stresses = [summaries[name] for name in ('tail_delay', 'double_friction', 'thin_depth')]
            coverage = all(day.get('window_bars', 0) > 0 and
                           5 * min(day['eligible_bars'], day['execution_fresh_bars']) >= 4 * day['window_bars']
                           for day in results['base']['days'])
            if not coverage or base['net'] is None:
                report['verdict'] = 'INCONCLUSIVE_DATA_OR_EXPOSURE'
            elif (base['net'] <= 0 or base['operational_failures']
                    or any(item['net'] is None or item['net'] < 0 or item['operational_failures']
                           for item in stresses)):
                report['verdict'] = 'REJECT'
            elif not all(bound > 0 for bound in base['lower_95_mean_daily_pnl'].values()):
                report['verdict'] = 'INCONCLUSIVE'
            else:
                report['verdict'] = 'REVIEW_FOR_PROSPECTIVE_SHADOW'
        content = canonical_json(report)
        if part == 'sealed':
            connection.execute('UPDATE experiment SET result=? WHERE singleton=1', (content,))
        return content
