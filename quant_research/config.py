"""Explicit research assumptions; these are not live account limits."""

from dataclasses import dataclass
from decimal import Decimal

from .serde import InputError, decimal_value, whole, strict_keys, fixed_decimal


@dataclass(frozen=True)
class CostConfig:
    half_spread_bps: Decimal
    slippage_bps: Decimal
    impact_bps: Decimal
    commission_per_share: Decimal
    minimum_commission: Decimal
    exchange_fee_bps: Decimal
    sell_fee_bps: Decimal


@dataclass(frozen=True)
class Config:
    schema_version: int
    mode: str
    symbol: str
    initial_cash: Decimal
    lookback: int
    target_fraction: Decimal
    max_position_fraction: Decimal
    max_shares: int
    max_order_notional: Decimal
    max_drawdown: Decimal
    participation_limit: Decimal
    costs: CostConfig


@dataclass(frozen=True)
class AdaptiveOverlay:
    band_bps: int = 0
    confirm_days: int = 1
    cadence: str = 'daily'
    cash_yield_annual_bps: Decimal = Decimal(0)


def parse_adaptive_overlay(raw):
    strict_keys(raw, AdaptiveOverlay.__dataclass_fields__, 'adaptive overlay')
    band = whole(raw['band_bps'], 'band_bps', minimum=0, maximum=5000)
    confirm = whole(raw['confirm_days'], 'confirm_days', minimum=1, maximum=60)
    cadence = raw['cadence']
    if cadence not in ('daily', 'weekly_end', 'monthly_end'):
        raise InputError('cadence must be daily, weekly_end, or monthly_end')
    cash_yield = decimal_value(raw['cash_yield_annual_bps'], 'cash_yield_annual_bps')
    if cash_yield > Decimal('2500'):
        raise InputError('cash_yield_annual_bps must not exceed 2500 bps')
    return AdaptiveOverlay(band_bps=band, confirm_days=confirm, cadence=cadence,
                           cash_yield_annual_bps=cash_yield)


@fixed_decimal
def parse_config(raw):
    strict_keys(raw, Config.__dataclass_fields__, 'configuration')
    if type(raw['schema_version']) is not int or raw['schema_version'] != 1:
        raise InputError('unsupported configuration schema')
    if raw['mode'] != 'simulation' or raw['symbol'] != 'SPY':
        raise InputError('only offline simulation of SPY is supported')
    strict_keys(raw['costs'], CostConfig.__dataclass_fields__, 'costs')
    costs = CostConfig(**{key: decimal_value(value, key)
                          for key, value in raw['costs'].items()})
    adverse_bps = costs.half_spread_bps + costs.slippage_bps + costs.impact_bps
    if adverse_bps * 5 >= 10000:
        raise InputError('cost stress would make sell fill price nonpositive')
    values = {name: decimal_value(raw[name], name, positive=True) for name in (
        'initial_cash', 'target_fraction', 'max_position_fraction',
        'max_order_notional', 'max_drawdown', 'participation_limit')}
    if not values['target_fraction'] <= values['max_position_fraction'] <= 1:
        raise InputError('target must be <= position fraction <= 1')
    if values['max_drawdown'] > 1 or values['participation_limit'] > 1:
        raise InputError('drawdown and participation fractions must be <= 1')
    return Config(schema_version=1, mode='simulation', symbol='SPY', costs=costs,
                  lookback=whole(raw['lookback'], 'lookback', minimum=2),
                  max_shares=whole(raw['max_shares'], 'max_shares'), **values)
