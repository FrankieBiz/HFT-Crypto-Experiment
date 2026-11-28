"""Unified fail-closed risk primitives shared across research, shadow, and control."""

from dataclasses import dataclass
from decimal import Decimal

from .serde import InputError, fixed_decimal, whole


@dataclass(frozen=True)
class DrawdownState:
    peak: Decimal
    maximum: Decimal
    halted: bool

    @fixed_decimal
    def mark(self, nav, threshold):
        if not isinstance(nav, Decimal) or not nav.is_finite() or nav < 0 or self.peak <= 0:
            raise InputError('invalid portfolio mark')
        peak = max(self.peak, nav)
        decline = (peak - nav) / peak
        return DrawdownState(peak, max(self.maximum, decline), self.halted or decline >= threshold)


@fixed_decimal
def check_order_limits(*, side, quantity, price, cash, shares, nav, max_units,
                       max_order_notional, max_position_notional=None,
                       max_position_fraction=None, reserved_buy_cash=Decimal(0),
                       pending_buy_units=0, pending_sell_units=0,
                       existing_buy_prices=(), halted=False):
    """Verify cash, inventory, unit, order-notional, and exposure invariants without netting."""
    whole(quantity, 'quantity')
    whole(shares, 'shares', minimum=0)
    whole(pending_buy_units, 'pending buy units', minimum=0)
    whole(pending_sell_units, 'pending sell units', minimum=0)
    if side not in ('BUY', 'SELL'):
        return False, 'UNSUPPORTED_SIDE'
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
        raise InputError('order price must be finite positive Decimal')
    for amount in (cash, nav, reserved_buy_cash):
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount < 0:
            raise InputError('monetary amounts must be finite nonnegative Decimals')
    if side == 'BUY' and halted:
        return False, 'HALTED'
    notional = quantity * price
    if notional > max_order_notional:
        return False, 'ORDER_NOTIONAL_LIMIT'
    if side == 'SELL':
        if pending_sell_units + quantity > shares:
            return False, 'INVENTORY_LIMIT'
        return True, 'ACCEPTED'
    total_units = shares + pending_buy_units + quantity
    if total_units > max_units:
        return False, 'SHARE_LIMIT'
    if notional > cash - reserved_buy_cash:
        return False, 'CASH_LIMIT'
    if max_position_notional is not None:
        worst_price = max([price, *existing_buy_prices])
        if total_units * worst_price > max_position_notional:
            return False, 'POSITION_NOTIONAL_LIMIT'
    if max_position_fraction is not None:
        if shares * price + notional > nav * max_position_fraction:
            return False, 'EXPOSURE_LIMIT'
    return True, 'ACCEPTED'
