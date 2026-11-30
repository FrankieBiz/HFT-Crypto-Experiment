"""Order transport confined to Alpaca Paper and its one-share NVDA IOC contract."""

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import os
import urllib.error
import urllib.request

from quant_common.serde import InputError, decimal_value
from .alpaca import MAX_RESPONSE, TRADING_URL, _get_json, _opener, authenticated_headers, environment_transport, tls_context

TERMINAL = frozenset({'canceled', 'expired', 'filled', 'rejected'})
PENDING = frozenset({'accepted', 'accepted_for_bidding', 'new', 'partially_filled',
                     'pending_cancel', 'pending_new'})


@dataclass(frozen=True, slots=True)
class Snapshot:
    account: str
    cash: Decimal
    shares: int
    order_ids: frozenset


class AlpacaPaper:
    def __init__(self, get, post):
        self.get = get
        self.post = post

    @classmethod
    def from_environment(cls):
        headers = {**authenticated_headers(os.environ), 'Content-Type': 'application/json'}
        opener = _opener(tls_context())

        def post(payload):
            # One attempt even for 429, timeout or 5xx. Only lookup can resolve the intent.
            request = urllib.request.Request(f'{TRADING_URL}/v2/orders',
                                             data=json.dumps(payload).encode(),
                                             headers=headers, method='POST')
            try:
                with opener.open(request, timeout=2.5) as response:
                    raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise InputError('paper receipt too large')
                return json.loads(raw)
            except urllib.error.HTTPError as error:
                error.close()
                raise InputError(f'paper submit outcome unknown (HTTP {error.code}); reconcile the durable client order ID') from None
            except (OSError, ValueError):
                raise InputError('paper submit outcome unknown; reconcile the durable client order ID') from None

        return cls(environment_transport(attempts=1, timeout=2.5), post)

    def _read(self, path, **parameters):
        return _get_json(self.get, TRADING_URL, path, parameters)

    def clock(self):
        return self._read('/v2/clock')

    def verify_nvda(self):
        asset = self._read('/v2/assets/NVDA')
        if (asset.get('symbol') != 'NVDA' or asset.get('status') != 'active'
                or asset.get('tradable') is not True):
            raise InputError('Alpaca Paper does not report NVDA as active and tradable')

    def account(self):
        account = self._read('/v2/account')
        identity = account['id']
        if (account.get('status') != 'ACTIVE' or account.get('trading_blocked') is not False
                or account.get('account_blocked') is not False or not isinstance(identity, str) or not identity):
            raise InputError('paper account is blocked or its identity is unavailable')
        return hashlib.sha256(identity.encode()).hexdigest(), decimal_value(account['cash'], 'paper account cash')

    def snapshot(self, opening):
        identity, cash = self.account()
        positions = self._read('/v2/positions')
        if not isinstance(positions, list) or len(positions) > 1:
            raise InputError('unexpected positions on the dedicated paper account')
        shares = 0
        if positions:
            position = positions[0]
            if (position.get('symbol') != 'NVDA' or position.get('side') != 'long'
                    or decimal_value(position['qty'], 'paper quantity') != 1):
                raise InputError('paper inventory must be flat or long one NVDA share')
            shares = 1
        orders = self._read('/v2/orders', status='all', after=opening, limit=500, nested='false')
        outstanding = self._read('/v2/orders', status='open', limit=1, nested='false')
        if (not isinstance(orders, list) or len(orders) >= 500
                or not isinstance(outstanding, list) or outstanding):
            raise InputError('paper account contains open orders or order history is incomplete')
        ids = set()
        for row in orders:
            client = row.get('client_order_id')
            if not isinstance(client, str) or not client or client in ids:
                raise InputError('paper account order identity is missing or duplicated')
            ids.add(client)
        return Snapshot(identity, cash, shares, frozenset(ids))

    def send(self, order):
        return self.post({'symbol': 'NVDA', 'qty': '1', 'side': order['side'], 'type': 'limit',
                          'time_in_force': 'ioc', 'limit_price': order['price'],
                          'client_order_id': order['client'], 'extended_hours': False})

    def lookup(self, client):
        return self._read('/v2/orders:by_client_order_id', client_order_id=client)


def terminal_fill(order, response):
    if (response.get('client_order_id') != order['client'] or response.get('symbol') != 'NVDA'
            or response.get('side') != order['side'] or response.get('type') != 'limit'
            or response.get('time_in_force') != 'ioc'
            or decimal_value(response['qty'], 'order quantity') != 1
            or decimal_value(response['limit_price'], 'reported limit', positive=True) != Decimal(order['price'])):
        raise InputError('paper receipt does not match the saved IOC intent')
    status = response.get('status')
    quantity = decimal_value(response['filled_qty'], 'filled quantity')
    if quantity not in (0, 1):
        raise InputError('unexpected fractional or excess fill; manually reconcile paper inventory')
    if status in PENDING:
        return None
    if status not in TERMINAL or (status == 'filled' and quantity != 1) or (status == 'rejected' and quantity):
        raise InputError('unexpected terminal paper order state')
    price = decimal_value(response['filled_avg_price'], 'fill price', positive=True) if quantity else None
    limit = Decimal(order['price'])
    if price is not None and (price > limit if order['side'] == 'buy' else price < limit):
        raise InputError('paper fill was outside the IOC limit')
    return status, price
