"""Alpaca market-data and paper account read-only transport."""

import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path

from quant_common.serde import InputError, _pairs, canonical_json, durable_sync, iso_date

DATA_URL = 'https://data.alpaca.markets'
TRADING_URL = 'https://paper-api.alpaca.markets'
KEY_VARIABLES = ('APCA_API_KEY_ID', 'APCA_API_SECRET_KEY')
MAX_RESPONSE = 32 * 1024 * 1024
MAX_PAGES = 1000
RETRYABLE = (429, 500, 502, 503, 504)
SYSTEM_CA_BUNDLE = "/etc/ssl/cert.pem"


def tls_context(system_bundle=SYSTEM_CA_BUNDLE):
    """Certificate-verifying TLS context; never disables verification.

    python.org macOS builds ship without CA certificates until 'Install Certificates'
    runs, so add the macOS system bundle when OpenSSL loaded no anchors of its own.
    """
    context = ssl.create_default_context()
    if not context.cert_store_stats()['x509_ca'] and Path(system_bundle).is_file():
        context.load_verify_locations(system_bundle)
    return context


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib copies custom headers, including API keys, onto redirects; refuse them."""

    def redirect_request(self, *args, **kwargs):
        return None


def _opener(context):
    return urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=context))


def authenticated_headers(environ):
    keys = [environ.get(name, '') for name in KEY_VARIABLES]
    if not all(keys):
        raise InputError('set APCA_API_KEY_ID and APCA_API_SECRET_KEY (free Alpaca paper-account keys)')
    return {'APCA-API-KEY-ID': keys[0], 'APCA-API-SECRET-KEY': keys[1],
            'Accept': 'application/json', 'User-Agent': 'hft-ibkr-research/1'}


def environment_transport(*, attempts=5, timeout=30, pause=time.sleep, environ=None):
    """Return `get(url)` authenticated with Alpaca paper keys from the environment."""
    headers = authenticated_headers(os.environ if environ is None else environ)
    opener = _opener(tls_context())

    def get(url):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != 'https' or parts.netloc not in ('data.alpaca.markets', 'paper-api.alpaca.markets'):
            raise InputError('market data and paper read-only hosts only')
        for attempt in range(attempts):
            last = attempt + 1 == attempts
            try:
                with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as response:
                    body = response.read(MAX_RESPONSE + 1)
                if len(body) > MAX_RESPONSE:
                    raise InputError('Alpaca response exceeds size limit')
                return body
            except urllib.error.HTTPError as error:
                error.close()
                if error.code in RETRYABLE and not last:
                    pause(min(60, 2 ** (attempt + 1)))
                    continue
                # No exception chaining: tracebacks stay free of request objects and headers.
                raise InputError(f'Alpaca HTTP {error.code} for {_redacted(url)}') from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
                if not last:
                    pause(min(60, 2 ** (attempt + 1)))
                    continue
                raise InputError(f'Alpaca request failed for {_redacted(url)}: {error}') from None
        raise InputError('Alpaca request attempts exhausted')
    return get


def _redacted(url):
    parts = urllib.parse.urlsplit(url)
    return f'{parts.scheme}://{parts.netloc}{parts.path}'


def _get_json(get, base, path, params):
    url = base + path + '?' + urllib.parse.urlencode(sorted(params.items()))
    try:
        return json.loads(get(url).decode('utf-8'), parse_float=Decimal, object_pairs_hook=_pairs)
    except (UnicodeError, ValueError) as error:
        if isinstance(error, InputError):
            raise
        raise InputError(f'invalid JSON from {path}: {error}') from error


def calendar_day(get, day):
    rows = _get_json(get, TRADING_URL, '/v2/calendar', {'start': day, 'end': day})
    if (not isinstance(rows, list) or len(rows) != 1 or rows[0].get('date') != day):
        raise InputError('the requested date is not a verified trading session')
    return rows[0]


def historical_quotes(get, start, end, feed):
    params = {'symbols': 'NVDA', 'start': start, 'end': end,
              'limit': 10000, 'sort': 'asc', 'feed': feed}
    seen = set()
    for _ in range(MAX_PAGES):
        page = _get_json(get, DATA_URL, '/v2/stocks/quotes', params)
        quotes = page['quotes'].get('NVDA', [])
        if not isinstance(quotes, list):
            raise InputError('invalid quotes response')
        yield from quotes
        token = page.get('next_page_token')
        if token is None:
            return
        if not isinstance(token, str) or not token or token in seen:
            raise InputError('invalid or repeating quote page token')
        seen.add(token)
        params['page_token'] = token
    raise InputError('historical quote page limit exceeded')


def paper_status(get):
    account = _get_json(get, TRADING_URL, '/v2/account', {})
    positions = _get_json(get, TRADING_URL, '/v2/positions', {})
    orders = _get_json(get, TRADING_URL, '/v2/orders', {'status': 'open', 'limit': 500})
    if not isinstance(positions, list) or not isinstance(orders, list):
        raise InputError('paper reconciliation responses are invalid')
    active = account['status'] == 'ACTIVE' and account['trading_blocked'] is False
    return {'mode': 'paper_read_only', 'active': active, 'position_count': len(positions),
            'open_order_count': len(orders), 'flat_and_idle': active and not positions and not orders}
