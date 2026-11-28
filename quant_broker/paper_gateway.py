"""Opt-in subprocess-isolated read-only IBKR Paper Gateway capture.

Never places, modifies, or cancels orders; never reads live trading ports;
and never prints raw broker account identifiers or error payloads.
"""
import argparse
import contextlib
from datetime import datetime, timezone
import ipaddress
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading

from quant_core.serde import InputError, canonical_json, whole
from .capture import ReadOnlyTransportProxy, REQUIRED_SUMMARY_TAGS
from .reconcile import ReadOnlyCaptureCollector

LOCAL_NETWORKS = tuple(ipaddress.ip_network(value) for value in
                       ('127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


def validate_paper_target(*, host='127.0.0.1', port=4002, client_id=91, timeout=15.0,
                          paper_confirmed=False, read_only_confirmed=False):
    if paper_confirmed is not True or read_only_confirmed is not True:
        raise InputError('explicit paper and read-only confirmations are required')
    try:
        address = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError as error:
        raise InputError('host must be a loopback or RFC1918 IPv4 literal') from error
    if not any(address in net for net in LOCAL_NETWORKS):
        raise InputError('host must be a loopback or RFC1918 IPv4 literal')
    if type(port) is not int or port != 4002:
        raise InputError('only paper Gateway port 4002 is permitted')
    whole(client_id, 'client_id', minimum=1, maximum=2147483647)
    if type(timeout) not in (int, float) or not 1.0 <= float(timeout) <= 30.0:
        raise InputError('timeout must be between 1 and 30 seconds')
    return {'host': str(address), 'port': port, 'client_id': client_id, 'timeout': float(timeout)}


def run_paper_capture_session(config, sdk=None):
    """Connect read-only via official ibapi SDK (or injected fake SDK) and normalize callbacks."""
    if sdk is None:
        try:
            from ibapi.client import EClient
            from ibapi.execution import ExecutionFilter
            from ibapi.wrapper import EWrapper
            sdk = (EWrapper, EClient, ExecutionFilter)
        except ModuleNotFoundError as error:
            return {'status': 'missing_sdk' if error.name == 'ibapi' else 'sdk_import_failed',
                    'orders_enabled': False, 'trading_readiness': 'blocked',
                    'detail': 'ibapi package not installed in active interpreter'}
        except Exception as error:
            return {'status': 'sdk_import_failed', 'orders_enabled': False,
                    'trading_readiness': 'blocked', 'detail': type(error).__name__}

    wrapper, client_cls, exec_filter_cls = sdk
    collector = ReadOnlyCaptureCollector(
        paper_confirmed=True, read_only_confirmed=True, client_id=config['client_id'],
    )
    done = threading.Event()
    ready_event = threading.Event()

    class _ReadOnlyWrapper(wrapper, client_cls):
        def __init__(self):
            wrapper.__init__(self)
            client_cls.__init__(self, self)

        def _check_complete(self):
            if all(collector.end_markers.values()) or collector.disconnected:
                done.set()

        def nextValidId(self, orderId):
            collector.on_next_valid_id(orderId, server_version=self.serverVersion())
            ready_event.set()

        def managedAccounts(self, accountsList):
            collector.on_managed_accounts(accountsList)

        def managedAccountsProtoBuf(self, message):
            collector.on_managed_accounts(getattr(message, 'accountsList', ''), via_protobuf=True)

        def position(self, account, contract, position, avgCost):
            collector.on_position(
                account=account, con_id=contract.conId, symbol=contract.symbol,
                sec_type=contract.secType, currency=contract.currency,
                multiplier=getattr(contract, 'multiplier', '1'),
                quantity=str(position), avg_cost=str(avgCost),
            )

        def positionEnd(self):
            collector.on_position_end()
            self._check_complete()

        def accountSummary(self, reqId, account, tag, value, currency):
            collector.on_account_summary(
                req_id=reqId, account=account, tag=tag, value=str(value), currency=currency,
            )

        def accountSummaryEnd(self, reqId):
            collector.on_account_summary_end(reqId)
            self._check_complete()

        def openOrder(self, orderId, contract, order, orderState):
            collector.on_open_order(
                account=getattr(order, 'account', ''), order_id=orderId,
                perm_id=getattr(order, 'permId', 0), client_id=getattr(order, 'clientId', 0),
                con_id=contract.conId, symbol=contract.symbol,
                sec_type=contract.secType, currency=contract.currency,
                multiplier=getattr(contract, 'multiplier', '1'),
                side=getattr(order, 'action', ''), total_quantity=str(getattr(order, 'totalQuantity', 0)),
                filled_quantity=str(getattr(order, 'filledQuantity', 0)),
                remaining_quantity='0',
                limit_price=str(order.lmtPrice) if getattr(order, 'lmtPrice', None) else None,
                status=getattr(orderState, 'status', ''),
            )

        def openOrderEnd(self):
            collector.on_open_order_end()
            self._check_complete()

        def execDetails(self, reqId, contract, execution):
            collector.on_exec_details(
                req_id=reqId, account=getattr(execution, 'acctNumber', ''),
                exec_id=getattr(execution, 'execId', ''), order_id=getattr(execution, 'orderId', 0),
                perm_id=getattr(execution, 'permId', 0), client_id=getattr(execution, 'clientId', 0),
                con_id=contract.conId, symbol=contract.symbol,
                sec_type=contract.secType, currency=contract.currency,
                multiplier=getattr(contract, 'multiplier', '1'),
                side=getattr(execution, 'side', ''), shares=str(getattr(execution, 'shares', 0)),
                price=str(getattr(execution, 'price', 0)),
                broker_time_raw=getattr(execution, 'time', ''),
            )

        def execDetailsEnd(self, reqId):
            collector.on_exec_details_end(reqId)
            self._check_complete()

        def commissionAndFeesReport(self, report):
            collector.on_commission_and_fees_report(
                exec_id=getattr(report, 'execId', ''),
                commission=str(getattr(report, 'commission', 0)),
                currency=getattr(report, 'currency', 'USD'),
            )

        def error(self, *args, **kwargs):
            code = args[2] if len(args) >= 4 and type(args[2]) is int else (
                args[1] if len(args) >= 3 and type(args[1]) is int else None)
            if code is not None:
                collector.on_error(code)
            self._check_complete()

        def connectionClosed(self):
            collector.disconnected = True
            done.set()

    try:
        app = _ReadOnlyWrapper()
    except Exception as error:
        return {'status': 'sdk_import_failed', 'orders_enabled': False,
                'trading_readiness': 'blocked', 'detail': type(error).__name__}

    proxy = ReadOnlyTransportProxy(app)
    try:
        proxy.connect(config['host'], config['port'], config['client_id'])
        threading.Thread(target=app.run, daemon=True).start()
        if not ready_event.wait(min(5.0, config['timeout'])):
            collector._add_blocker('NEXT_VALID_ID_TIMEOUT')
        else:
            proxy.reqPositions()
            proxy.reqAccountSummary(collector.summary_req_id, 'All', ','.join(REQUIRED_SUMMARY_TAGS))
            proxy.reqAllOpenOrders()
            proxy.reqExecutions(collector.exec_req_id, exec_filter_cls())
            done.wait(config['timeout'])
    except Exception as error:
        collector._add_blocker(f'TRANSPORT_ERROR_{type(error).__name__}')
    finally:
        for cleanup in (lambda: proxy.cancelPositions(),
                        lambda: proxy.cancelAccountSummary(collector.summary_req_id),
                        lambda: proxy.disconnect()):
            try:
                cleanup()
            except Exception:
                pass
    return collector.finalize()


def capture_paper_isolated(config):
    """Run Paper Gateway capture inside a clean isolated child subprocess with hard deadline."""
    command = [
        sys.executable, '-I', '-m', 'quant_broker', 'capture-paper', '--worker',
        '--host', config['host'], '--port', str(config['port']),
        '--client-id', str(config['client_id']), '--timeout', str(config['timeout']),
        '--confirm-paper', '--confirm-read-only',
    ]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=config['timeout'] + 5.0)
    except subprocess.TimeoutExpired:
        return {'status': 'process_timeout', 'orders_enabled': False, 'trading_readiness': 'blocked'}
    except OSError as error:
        return {'status': 'worker_failed', 'orders_enabled': False, 'trading_readiness': 'blocked',
                'detail': type(error).__name__}
    try:
        report = json.loads(proc.stdout)
        if isinstance(report, dict) and report.get('orders_enabled') is False:
            return report
    except ValueError:
        pass
    return {'status': 'invalid_worker_result', 'orders_enabled': False, 'trading_readiness': 'blocked'}
