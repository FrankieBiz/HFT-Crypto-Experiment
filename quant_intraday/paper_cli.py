"""Paper command entry points and evidence checks before opening the broker connection."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from time import time_ns

from quant_common.artifacts import source_identity
from quant_common.serde import InputError, canonical_json, iso_date, read_json, read_json_document, whole
from .alpaca import calendar_day
from .broker import AlpacaPaper
from .capture import capture
from .data import NY, Policy, parse_manifest, timestamp
from .paper import PaperSession, paper_journal
from .strategy import SECOND
from .study import cohort, fingerprint


def commands(subparsers):
    run = subparsers.add_parser('paper-run', help='Run NVDA automation on Alpaca Paper after validation')
    for name in ('study-registry', 'study-manifest', 'shadow-review', 'journal', 'halt-file', 'output'):
        run.add_argument('--' + name, type=Path, required=True)
    run.add_argument('--lot-shares', type=int, required=True)
    run.add_argument('--condition', required=True, action='append')
    run.add_argument('--confirm-paper-orders', required=True, action='store_true')
    run.add_argument('--confirm-ioc-enabled', required=True, action='store_true',
                     help='Confirm the dedicated Alpaca Paper account is enabled for whole-share IOC limits')
    recover = subparsers.add_parser('paper-reconcile', help='Read paper broker state and reconcile the saved journal')
    recover.add_argument('--journal', type=Path, required=True)
    recover.add_argument('--session', required=True)


def validate_evidence(manifest, registry, review_file, lot, conditions):
    raw, content = read_json_document(manifest)
    kind, policy, sessions = parse_manifest(raw, manifest)
    provenance = f'Alpaca historical IEX/SIP; lot shares={lot}; eligible conditions={sorted(conditions)}'
    sealed_sessions = cohort(kind, sessions, 'sealed')
    if raw['provenance'] != provenance:
        raise InputError('a frozen 120-session Alpaca study with matching quote settings is required')
    digest = hashlib.sha256(content).hexdigest()
    db = sqlite3.connect(registry.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        row = db.execute('SELECT identity, result FROM experiment WHERE singleton=1').fetchone()
    finally:
        db.close()
    if row is None or row[0] != fingerprint(digest) or not row[1]:
        raise InputError('the study registry has no sealed result for these inputs and this build')
    sealed = json.loads(row[1])
    if (sealed.get('verdict') != 'REVIEW_FOR_PROSPECTIVE_SHADOW'
            or sealed.get('cohort') != 'sealed' or sealed.get('manifest_sha256') != digest
            or sealed['scenarios']['base']['summary'].get('frequency_target_met') is not True):
        raise InputError('sealed study did not meet the economic and frequency criteria')
    review = read_json(review_file)
    source = source_identity(package='quant_intraday')['source_sha256']
    if (review.get('mode') != 'prospective_observation' or review.get('paper_candidate') is not True
            or review.get('strategy_source') != source or review.get('policy') != raw['policy']
            or review.get('lot_shares') != lot or review.get('conditions') != sorted(conditions)
            or review.get('sealed_manifest_sha256') != digest
            or review.get('sealed_report_sha256') != hashlib.sha256(canonical_json(sealed).encode()).hexdigest()):
        raise InputError('a passing prospective review of this study, policy and build is required')
    captures = review['sessions']
    dates = {iso_date(item['day'], 'shadow session') for item in captures}
    today = datetime.now(NY).date()
    if (len(captures) != 20 or len(dates) != 20
            or min(dates) <= iso_date(sealed_sessions[-1].day, 'last sealed session') or max(dates) >= today):
        raise InputError('20 completed prospective shadow sessions must follow the sealed study')
    if (review['prospective_median_unique_signals'] < 5
            or review['maximum_session_p95_delay_ms'] > 500
            or any(not .8 <= item['eligible_fraction'] <= 1 for item in captures)):
        raise InputError('prospective signal, delay, or quote eligibility criteria failed')
    return policy


def session_bounds(get, day):
    iso_date(day, 'paper session')
    row = calendar_day(get, day)
    if row['open'] != '09:30' or row['close'] not in ('13:00', '16:00'):
        raise InputError('unexpected paper session hours')
    return tuple(timestamp(datetime.fromisoformat(f'{day}T{row[key]}').replace(tzinfo=NY)
                           .astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
                 for key in ('open', 'close'))


def run(args):
    lot = whole(args.lot_shares, 'shares per quote unit')
    flags = frozenset(args.condition)
    policy = validate_evidence(args.study_manifest, args.study_registry, args.shadow_review, lot, flags)
    paths = (args.journal, args.halt_file, args.output, args.study_manifest, args.study_registry, args.shadow_review)
    if len({path.resolve() for path in paths}) != len(paths):
        raise InputError('paper outputs and evidence must use distinct paths')
    if args.output.exists() or args.output.is_symlink() or not args.output.parent.is_dir():
        raise InputError('paper capture must be a new file in an existing directory')
    broker = AlpacaPaper.from_environment()
    day = datetime.now(NY).date().isoformat()
    opening, closing = session_bounds(broker.get, day)
    clock = datetime.fromisoformat(broker.clock()['timestamp'])
    if clock.utcoffset() is None or abs(clock.timestamp() - time_ns() / SECOND) > 2:
        raise InputError('paper broker and local clocks disagree')
    if time_ns() >= closing:
        raise InputError('paper session is already closed')
    broker.verify_nvda()
    with paper_journal(args.journal) as db:
        engine = PaperSession(db, broker, day, opening, closing, policy, args.halt_file)
        engine.verify_account()
        capture(args.output, opening, closing, policy, lot, flags, on_tick=engine.tick)
        engine.finish()
        _print_summary(engine)


def reconcile(args):
    day = iso_date(args.session, 'paper session').isoformat()
    if not args.journal.is_file():
        raise InputError('an existing paper journal is required')
    with paper_journal(args.journal) as db:
        row = db.execute('SELECT policy FROM sessions WHERE day=?', (day,)).fetchone()
        if row is None:
            raise InputError('paper session is absent from the journal')
        broker = AlpacaPaper.from_environment()
        opening, closing = session_bounds(broker.get, day)
        engine = PaperSession(db, broker, day, opening, closing,
                              Policy.parse(json.loads(row['policy'])), args.journal)
        engine.verify_account()
        _print_summary(engine)


def _print_summary(engine):
    print(canonical_json({'mode': 'alpaca_paper', 'session': engine.day,
                          'orders': len(engine.rows()),
                          'unresolved_intent': engine.pending() is not None,
                          'position': int(engine.inventory()[0] is not None)}), end='')
