"""Strictly read-only IBKR callback records, allowlisted transport, and privacy aliasing."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re

from quant_core.serde import InputError, whole

ALLOWED_CLIENT_METHODS = frozenset({
    'connect', 'disconnect',
    'reqPositions', 'cancelPositions',
    'reqAccountSummary', 'cancelAccountSummary',
    'reqAllOpenOrders', 'reqExecutions',
})
FORBIDDEN_CLIENT_METHODS = frozenset({
    'placeOrder', 'cancelOrder', 'reqGlobalCancel', 'exerciseOptions',
    'reqOpenOrders', 'reqAutoOpenOrders', 'reqIds',
})
REQUIRED_SUMMARY_TAGS = ('AccountType', 'NetLiquidation', 'TotalCashValue',
                         'SettledCash', 'AvailableFunds', 'ExcessLiquidity')
CONTRACT_SYMBOL_RE = re.compile(r'[A-Z0-9.-]{1,16}\Z')


def clean_decimal(value, name, *, allow_negative=True):
    """Parse finite bounded IBKR numeric values, rejecting unset sentinels."""
    if isinstance(value, bool):
        raise InputError(f'{name}: boolean is not numeric')
    try:
        num = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as error:
        raise InputError(f'{name}: invalid decimal') from error
    if not num.is_finite():
        raise InputError(f'{name}: nonfinite value')
    # Reject IBKR UNSET_DOUBLE / UNSET_DECIMAL (~1.797e308, 2^31-1 sentinel, >=1e18).
    if num.copy_abs() >= Decimal('1e15'):
        raise InputError(f'{name}: sentinel or unbounded magnitude')
    if not allow_negative and num < 0:
        raise InputError(f'{name}: negative value rejected')
    return num


@dataclass(frozen=True)
class ContractIdentity:
    con_id: int
    symbol: str
    sec_type: str
    currency: str
    multiplier: str

    @classmethod
    def from_fields(cls, *, con_id, symbol, sec_type, currency, multiplier=''):
        cid = whole(con_id, 'conId', minimum=1)
        if not isinstance(symbol, str) or not CONTRACT_SYMBOL_RE.fullmatch(symbol):
            raise InputError('invalid contract symbol')
        if not isinstance(sec_type, str) or not sec_type.strip():
            raise InputError('secType required')
        if not isinstance(currency, str) or not re.fullmatch(r'[A-Z]{3}', currency):
            raise InputError('3-letter ISO currency required')
        mult = str(multiplier or '1').strip()
        return cls(cid, symbol, sec_type, currency, mult)


@dataclass(frozen=True)
class AccountSummaryObservation:
    receive_index: int
    req_id: int
    account_alias: str
    tag: str
    value: Decimal
    currency: str
    received_offset_ms: int


@dataclass(frozen=True)
class PositionObservation:
    receive_index: int
    account_alias: str
    contract: ContractIdentity
    quantity: Decimal
    avg_cost: Decimal
    received_offset_ms: int


@dataclass(frozen=True)
class OpenOrderObservation:
    receive_index: int
    account_alias: str
    order_id: int
    perm_id: int
    client_id: int
    contract: ContractIdentity
    side: str
    total_quantity: Decimal
    filled_quantity: Decimal
    remaining_quantity: Decimal
    limit_price: Decimal | None
    status: str
    received_offset_ms: int


@dataclass(frozen=True)
class ExecutionObservation:
    receive_index: int
    req_id: int
    account_alias: str
    exec_id: str
    order_id: int
    perm_id: int
    client_id: int
    contract: ContractIdentity
    side: str
    shares: Decimal
    price: Decimal
    broker_time_raw: str
    received_offset_ms: int


@dataclass(frozen=True)
class CommissionObservation:
    receive_index: int
    exec_id: str
    commission: Decimal
    currency: str
    received_offset_ms: int


class ReadOnlyTransportProxy:
    """Hard boundary ensuring only allowlisted read-only methods can ever be invoked."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        if name in FORBIDDEN_CLIENT_METHODS or name not in ALLOWED_CLIENT_METHODS:
            raise InputError(f'read-only boundary forbids broker method: {name}')
        return getattr(self._client, name)
