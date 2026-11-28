"""Asynchronous read-only IBKR observation collector and fail-closed consistency assessment."""

from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
import re

from quant_core.serde import InputError, whole
from .capture import (
    AccountSummaryObservation,
    CommissionObservation,
    ContractIdentity,
    ExecutionObservation,
    OpenOrderObservation,
    PositionObservation,
    REQUIRED_SUMMARY_TAGS,
    ReadOnlyTransportProxy,
    clean_decimal,
)

LIMITATIONS = [
    'Observation snapshot only; no combination of four *End markers certifies atomic broker state.',
    'Local receive_index reflects callback arrival order, not exchange/IBKR global event ordering.',
    'Orders, binding calls, and trading authority remain permanently disabled (orders_enabled=false).',
    'Account IDs are mapped to PAPER_PRIMARY in process memory and never persisted or logged.',
    'SettledCash vs TotalCashValue/AvailableFunds funding eligibility requires account-specific verification.',
]


class ReadOnlyCaptureCollector:
    """Stateful single-generation collector normalizing callbacks with strict privacy redaction."""

    def __init__(self, *, generation=1, paper_confirmed=False, read_only_confirmed=False,
                 client_id=91, clock=None):
        if paper_confirmed is not True or read_only_confirmed is not True:
            raise InputError('explicit paper and read-only confirmations are required')
        whole(generation, 'generation', minimum=1)
        whole(client_id, 'client_id', minimum=1, maximum=2147483647)  # Never 0 (master/auto-bind)
        self.generation = generation
        self.client_id = client_id
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.started_at = self._clock()
        self.completed_at = None
        self._seq = 0
        self._account_map = {}  # raw_account_id -> 'PAPER_PRIMARY' (never emitted!)
        self.blockers = []
        self.ready = False
        self.server_version = None
        self.disconnected = False
        self.summary_req_id = 9001
        self.exec_req_id = 9002

        self.positions = []
        self.summaries = []
        self.open_orders = []
        self.executions = []
        self.commissions = {}
        self.end_markers = {'positions': False, 'summary': False, 'open_orders': False, 'executions': False}
        self._seen_protobuf_managed = False
        self._seen_legacy_managed = False
        self._seen_comm_exec_ids = set()

    def _next_index(self):
        self._seq += 1
        return self._seq

    def _alias_account(self, raw_account):
        if not isinstance(raw_account, str) or not raw_account.strip():
            self._add_blocker('MISSING_ACCOUNT_IDENTIFIER')
            return 'UNKNOWN_ACCOUNT'
        acct = raw_account.strip()
        if acct not in self._account_map:
            if self._account_map:
                self._add_blocker('MULTIPLE_ACCOUNTS_UNSUPPORTED')
                return 'UNSUPPORTED_SECONDARY'
            self._account_map[acct] = 'PAPER_PRIMARY'
        return self._account_map[acct]

    def _add_blocker(self, code):
        if code not in self.blockers:
            self.blockers.append(code)

    def on_next_valid_id(self, order_id, *, server_version=None, via_protobuf=False):
        if type(order_id) is not int or order_id < 0:
            self._add_blocker('INVALID_NEXT_VALID_ID')
            return
        self.ready = True
        if server_version is not None:
            self.server_version = server_version

    def on_managed_accounts(self, accounts_csv, *, via_protobuf=False):
        if via_protobuf:
            if self._seen_legacy_managed:
                return
            self._seen_protobuf_managed = True
        else:
            if self._seen_protobuf_managed:
                return
            self._seen_legacy_managed = True
        parts = [item.strip() for item in str(accounts_csv).split(',') if item.strip()]
        if len(parts) != 1:
            self._add_blocker('MULTIPLE_OR_EMPTY_MANAGED_ACCOUNTS')
            return
        self._alias_account(parts[0])

    def on_position(self, *, account, con_id, symbol, sec_type, currency, multiplier='1',
                    quantity, avg_cost, offset_ms=0):
        alias = self._alias_account(account)
        if alias != 'PAPER_PRIMARY':
            return
        contract = ContractIdentity.from_fields(
            con_id=con_id, symbol=symbol, sec_type=sec_type, currency=currency, multiplier=multiplier,
        )
        qty = clean_decimal(quantity, 'position.quantity')
        avg = clean_decimal(avg_cost, 'position.avg_cost', allow_negative=False)
        if self.end_markers['positions']:
            self._add_blocker('POSITION_CHANGED_DURING_CAPTURE')
        if currency != 'USD':
            self._add_blocker('NON_USD_POSITION')
        if qty != int(qty):
            self._add_blocker('FRACTIONAL_POSITION_UNSUPPORTED')
        self.positions.append(PositionObservation(
            self._next_index(), alias, contract, qty, avg, offset_ms,
        ))

    def on_position_end(self):
        self.end_markers['positions'] = True

    def on_account_summary(self, *, req_id, account, tag, value, currency, offset_ms=0):
        if req_id != self.summary_req_id:
            self._add_blocker('STALE_SUMMARY_REQUEST_ID')
            return
        alias = self._alias_account(account)
        if alias != 'PAPER_PRIMARY':
            return
        if self.end_markers['summary']:
            self._add_blocker('SUMMARY_CHANGED_DURING_CAPTURE')
        if tag == 'AccountType':
            # String label like INDIVIDUAL/CASH/MARGIN; never numeric.
            self.summaries.append({'receive_index': self._next_index(), 'req_id': req_id,
                                   'account_alias': alias, 'tag': tag,
                                   'value': str(value).strip()[:32], 'currency': str(currency),
                                   'received_offset_ms': offset_ms})
            return
        val = clean_decimal(value, f'summary.{tag}')
        if val < 0:
            self._add_blocker(f'NEGATIVE_SUMMARY_{tag}')
        self.summaries.append(asdict(AccountSummaryObservation(
            self._next_index(), req_id, alias, str(tag), val, str(currency), offset_ms,
        )))

    def on_account_summary_end(self, req_id):
        if req_id == self.summary_req_id:
            self.end_markers['summary'] = True

    def on_open_order(self, *, account, order_id, perm_id, client_id, con_id, symbol,
                      sec_type, currency, multiplier='1', side, total_quantity,
                      filled_quantity, remaining_quantity, limit_price, status, offset_ms=0):
        alias = self._alias_account(account)
        if alias != 'PAPER_PRIMARY':
            return
        if self.end_markers['open_orders']:
            self._add_blocker('OPEN_ORDERS_CHANGED_DURING_CAPTURE')
        contract = ContractIdentity.from_fields(
            con_id=con_id, symbol=symbol, sec_type=sec_type, currency=currency, multiplier=multiplier,
        )
        tot = clean_decimal(total_quantity, 'openOrder.totalQuantity', allow_negative=False)
        filled = clean_decimal(filled_quantity, 'openOrder.filledQuantity', allow_negative=False)
        rem = clean_decimal(remaining_quantity, 'openOrder.remainingQuantity', allow_negative=False)
        lim = clean_decimal(limit_price, 'openOrder.limitPrice', allow_negative=False) if limit_price is not None else None
        self.open_orders.append(OpenOrderObservation(
            self._next_index(), alias, order_id, perm_id, client_id, contract,
            str(side), tot, filled, rem, lim, str(status), offset_ms,
        ))
        self._add_blocker('OUTSTANDING_OPEN_ORDERS_PRESENT')

    def on_open_order_end(self):
        self.end_markers['open_orders'] = True

    def on_exec_details(self, *, req_id, account, exec_id, order_id, perm_id, client_id,
                        con_id, symbol, sec_type, currency, multiplier='1', side,
                        shares, price, broker_time_raw, offset_ms=0):
        if req_id != self.exec_req_id:
            self._add_blocker('STALE_EXECUTION_REQUEST_ID')
            return
        alias = self._alias_account(account)
        if alias != 'PAPER_PRIMARY':
            return
        if self.end_markers['executions']:
            self._add_blocker('EXECUTION_CHANGED_DURING_CAPTURE')
        contract = ContractIdentity.from_fields(
            con_id=con_id, symbol=symbol, sec_type=sec_type, currency=currency, multiplier=multiplier,
        )
        obs = ExecutionObservation(
            self._next_index(), req_id, alias, str(exec_id), order_id, perm_id, client_id,
            contract, str(side), clean_decimal(shares, 'exec.shares', allow_negative=False),
            clean_decimal(price, 'exec.price', allow_negative=False),
            str(broker_time_raw)[:64], offset_ms,
        )
        # Detect execution corrections / conflicting duplicates by exec_id.
        prior = next((e for e in self.executions if e.exec_id == obs.exec_id), None)
        if prior is not None:
            if (prior.shares, prior.price, prior.side) != (obs.shares, obs.price, obs.side):
                self._add_blocker('EXECUTION_CORRECTION_OR_CONFLICT')
            return
        self.executions.append(obs)

    def on_exec_details_end(self, req_id):
        if req_id == self.exec_req_id:
            self.end_markers['executions'] = True

    def on_commission_and_fees_report(self, *, exec_id, commission, currency, offset_ms=0, via_protobuf=False):
        eid = str(exec_id)
        if eid in self._seen_comm_exec_ids:
            # Deduplicate legacy vs protobuf double dispatch; flag conflicting amounts.
            existing = self.commissions[eid]
            val = clean_decimal(commission, 'commission', allow_negative=False)
            if val != existing.commission or str(currency) != existing.currency:
                self._add_blocker('COMMISSION_CONFLICT')
            return
        self._seen_comm_exec_ids.add(eid)
        self.commissions[eid] = CommissionObservation(
            self._next_index(), eid,
            clean_decimal(commission, 'commission', allow_negative=False),
            str(currency), offset_ms,
        )

    def on_error(self, code):
        # Never store raw SDK error text (may leak account IDs). Record code only.
        if code in (1100, 1300, 501, 502, 503, 504):
            self.disconnected = True
            self._add_blocker(f'BROKER_ERROR_{code}')

    def finalize(self):
        self.completed_at = self._clock()
        all_markers = all(self.end_markers.values())
        usd_tags = {row['tag'] for row in self.summaries if row['currency'] in ('USD', '')}
        missing_tags = [t for t in REQUIRED_SUMMARY_TAGS if t not in usd_tags]
        if missing_tags:
            self._add_blocker('MISSING_REQUIRED_SUMMARY_TAGS')

        exec_ids = {e.exec_id for e in self.executions}
        comm_ids = set(self.commissions.keys())
        missing_comm = sorted(exec_ids - comm_ids)
        orphan_comm = sorted(comm_ids - exec_ids)
        if not exec_ids:
            commission_coverage = 'not_applicable' if all_markers else 'incomplete'
        elif not missing_comm and not orphan_comm:
            commission_coverage = 'complete'
        else:
            commission_coverage = 'incomplete'
            if missing_comm:
                self._add_blocker('MISSING_COMMISSION_REPORT')
            if orphan_comm:
                self._add_blocker('ORPHAN_COMMISSION_REPORT')

        if any(b in self.blockers for b in ('MULTIPLE_ACCOUNTS_UNSUPPORTED', 'MULTIPLE_OR_EMPTY_MANAGED_ACCOUNTS')):
            status = 'blocked'
        elif self.disconnected or not self.ready or not all_markers:
            status = 'capture_incomplete'
        else:
            status = 'capture_complete'

        # Always keep coherence not_certified and trading_readiness blocked per design spec!
        self._add_blocker('COHERENCE_NOT_CERTIFIED')
        self._add_blocker('CASH_FUNDING_POLICY_UNVERIFIED')

        return {
            'schema_version': 1,
            'mode': 'ibkr_paper_readonly_observations',
            'data_kind': 'broker_observation',
            'status': status,
            'orders_enabled': False,
            'trading_readiness': 'blocked',
            'coherence': 'not_certified',
            'cash_funding_policy': 'unverified',
            'commission_coverage': commission_coverage,
            'generation': self.generation,
            'client_id': self.client_id,
            'server_version': self.server_version,
            'started_at': self.started_at.isoformat(),
            'completed_at': self.completed_at.isoformat(),
            'end_markers': dict(self.end_markers),
            'blockers': list(self.blockers),
            'summary_rows': list(self.summaries),
            'positions': [asdict(p) for p in self.positions],
            'open_orders': [asdict(o) for o in self.open_orders],
            'executions': [asdict(e) for e in self.executions],
            'commissions': {k: asdict(v) for k, v in sorted(self.commissions.items())},
            'limitations': LIMITATIONS,
        }


def run_capture_with_transport(transport_client, *, host='127.0.0.1', port=4002,
                               client_id=91, paper_confirmed=False, read_only_confirmed=False,
                               driver=None, clock=None):
    """Run read-only observation sequence strictly through the allowlisted proxy."""
    collector = ReadOnlyCaptureCollector(
        paper_confirmed=paper_confirmed,
        read_only_confirmed=read_only_confirmed,
        client_id=client_id,
        clock=clock,
    )
    proxy = ReadOnlyTransportProxy(transport_client)
    proxy.connect(host, port, client_id)
    try:
        proxy.reqPositions()
        proxy.reqAccountSummary(collector.summary_req_id, 'All', ','.join(REQUIRED_SUMMARY_TAGS))
        proxy.reqAllOpenOrders()
        proxy.reqExecutions(collector.exec_req_id, {})
        if driver is not None:
            driver(collector)
    finally:
        try:
            proxy.cancelPositions()
        except Exception:
            pass
        try:
            proxy.cancelAccountSummary(collector.summary_req_id)
        except Exception:
            pass
        proxy.disconnect()
    return collector.finalize()


def reconcile_shadow_against_broker(shadow_book, broker_snapshot, *, symbol='SPY', tolerance=Decimal('0.01')):
    """Compare declared local SIM book balances/positions against read-only broker snapshot."""
    if tolerance < 0 or not tolerance.is_finite():
        raise InputError('tolerance must be nonnegative finite Decimal')
    if not isinstance(broker_snapshot, dict) or broker_snapshot.get('orders_enabled') is not False:
        raise InputError('reconciliation requires a read-only broker_snapshot with orders_enabled=False')
    discrepancies = []
    if broker_snapshot.get('status') != 'capture_complete':
        discrepancies.append({'code': 'BROKER_CAPTURE_INCOMPLETE', 'detail': str(broker_snapshot.get('status'))})
    if broker_snapshot.get('open_orders'):
        discrepancies.append({'code': 'UNEXPECTED_OPEN_ORDERS', 'count': len(broker_snapshot['open_orders'])})

    summary = {row['tag']: Decimal(str(row['value']))
               for row in broker_snapshot.get('summary_rows', [])
               if row.get('tag') in REQUIRED_SUMMARY_TAGS and row.get('tag') != 'AccountType'}
    shadow_cash = Decimal(str(shadow_book['cash']))
    shadow_settled = Decimal(str(shadow_book['settled_cash']))
    shadow_shares = int(shadow_book['shares'])

    broker_cash = summary.get('TotalCashValue')
    broker_settled = summary.get('SettledCash')
    if broker_cash is None or (broker_cash - shadow_cash).copy_abs() > tolerance:
        discrepancies.append({'code': 'CASH_MISMATCH', 'shadow': str(shadow_cash),
                              'broker': str(broker_cash) if broker_cash is not None else None})
    if broker_settled is None or (broker_settled - shadow_settled).copy_abs() > tolerance:
        discrepancies.append({'code': 'SETTLED_CASH_MISMATCH', 'shadow': str(shadow_settled),
                              'broker': str(broker_settled) if broker_settled is not None else None})

    broker_shares = Decimal(0)
    for pos in broker_snapshot.get('positions', []):
        contract = pos.get('contract', {})
        if contract.get('symbol') == symbol:
            broker_shares += Decimal(str(pos.get('quantity', '0')))
    if broker_shares != Decimal(shadow_shares):
        discrepancies.append({'code': 'POSITION_MISMATCH', 'symbol': symbol,
                              'shadow': shadow_shares, 'broker': str(broker_shares)})

    return {
        'schema_version': 1,
        'mode': 'offline_broker_shadow_reconciliation',
        'symbol': symbol,
        'matched': not discrepancies,
        'trading_readiness': broker_snapshot.get('trading_readiness', 'blocked'),
        'discrepancies': discrepancies,
        'shadow': {'cash': str(shadow_cash), 'settled_cash': str(shadow_settled), 'shares': shadow_shares},
        'broker': {'cash': str(broker_cash) if broker_cash is not None else None,
                   'settled_cash': str(broker_settled) if broker_settled is not None else None,
                   'shares': str(broker_shares), 'net_liquidation': str(summary.get('NetLiquidation')) if 'NetLiquidation' in summary else None},
    }
