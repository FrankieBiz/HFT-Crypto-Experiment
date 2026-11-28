"""Calendar-aware T+1 settlement calculation and unsettled cash tracking."""

from datetime import date, timedelta
from decimal import Decimal

from quant_core.serde import InputError, fixed_decimal, iso_date, whole


def next_settlement_session(trade_session, *, sessions=None, settlement_days=1):
    """Compute the settlement date for a trade using exchange sessions when supplied, else weekdays."""
    if isinstance(trade_session, str):
        trade_date = iso_date(trade_session, 'trade_session')
    elif isinstance(trade_session, date):
        trade_date = trade_session
    else:
        raise InputError('trade_session must be ISO date or date object')
    whole(settlement_days, 'settlement_days', minimum=0, maximum=5)
    if settlement_days == 0:
        return trade_date
    if sessions:
        ordered = sorted({s if isinstance(s, date) else iso_date(s, 'session') for s in sessions})
        later = [s for s in ordered if s > trade_date]
        if len(later) >= settlement_days:
            return later[settlement_days - 1]
    remaining = settlement_days
    cursor = trade_date
    while remaining > 0:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            remaining -= 1
    return cursor


@fixed_decimal
def split_due_settlements(pending_records, on_session):
    """Return (due_amount, remaining_records) for proceeds settling on or before `on_session`."""
    target = on_session if isinstance(on_session, date) else iso_date(on_session, 'on_session')
    due = Decimal(0)
    remaining = []
    for item in pending_records:
        settle_on = item['settle_date'] if isinstance(item['settle_date'], date) else iso_date(item['settle_date'], 'settle_date')
        amount = Decimal(str(item['amount']))
        if settle_on <= target:
            due += amount
        else:
            remaining.append({'session': item['session'], 'settle_date': settle_on.isoformat(), 'amount': format(amount, 'f')})
    return due, remaining
