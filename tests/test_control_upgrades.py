from decimal import Decimal as D
import unittest

from quant_control.domain import parse_event, validate_config
from quant_control.engine import EngineState, apply_event
from quant_control.pacing import (
    HistoricalBarPacer,
    OrderEfficiencyMonitor,
    OutboundPacer,
    PRIORITY_CANCEL,
    PRIORITY_ORDER,
)
from test_control_domain import control_config, event_raw, intent_raw


class ControlUpgradesTests(unittest.TestCase):
    def _ready(self, cfg_updates=None):
        cfg = validate_config(control_config(**(cfg_updates or {})))
        state = EngineState.initial(cfg)
        seq = 0
        def send(kind, payload=None, t=0):
            nonlocal state, seq
            seq += 1
            tr = apply_event(state, parse_event(event_raw(kind, payload, seq, t)), cfg)
            state = tr.state
            return tr.outputs
        send('begin_reconciliation')
        send('quote', {'bid': '99', 'ask': '100', 'received_ms': 0, 'data_type': 'realtime'})
        for comp, data in (
            ('positions', {'account': 'SIM', 'instrument': 'SPY', 'quantity': 0}),
            ('orders', {'orders': []}),
            ('executions', {'executions': []}),
            ('account', {'account': 'SIM', 'currency': 'USD', 'cash': '1000', 'equity': '1000', 'received_ms': 0}),
        ):
            send('snapshot', {'generation': state.generation, 'component': comp, 'as_of': 0, 'complete': True, 'data': data})
        send('reset', {'generation': state.generation})
        return cfg, state, send

    def test_commission_reservation_and_fill_deduction(self):
        # 10 shares @ $100 = $1000 + $1 min commission = $1001 > $1000 cash -> must reject!
        _, state, send = self._ready({'minimum_commission': '1'})
        out = send('intent', intent_raw(id='b10', quantity=10, price='100'))
        self.assertEqual(out[0]['type'], 'decision_rejected')
        self.assertEqual(out[0]['reason'], 'CASH_LIMIT')

        # 9 shares @ $100 = $900 + $1 fee = $901 <= $1000 -> accepted, fill deducts fee cleanly.
        out2 = send('intent', intent_raw(id='b9', quantity=9, price='100'))
        self.assertEqual(out2[0]['type'], 'submit_simulated')
        send('fill', {'execution_id': 'f1', 'intent_id': 'b9', 'side': 'BUY',
                      'quantity': 9, 'price': '100', 'broker_sequence': 1, 'fees': '1'})
        # Remaining cash = 1000 - 900 - 1 = 99, so even 1 share @ $100 is rejected for CASH_LIMIT!
        out3 = send('intent', intent_raw(id='b1', quantity=1, price='100'), t=1)
        self.assertEqual(out3[0]['reason'], 'CASH_LIMIT')

    def test_gtd_expiry_and_ibkr_error_2103_and_100(self):
        cfg, state, send = self._ready()
        payload = intent_raw(id='gtd-1', quantity=2, created=0, expires=1000)
        payload['good_till_ms'] = 30
        out = send('intent', payload, t=0)
        self.assertEqual(out[0]['type'], 'submit_simulated')
        send('ack', {'intent_id': 'gtd-1'}, t=5)
        cancel_out = send('timer', t=30)
        self.assertEqual(cancel_out[0]['type'], 'cancel_simulated')
        self.assertEqual(cancel_out[0]['reason'], 'GTD_EXPIRED')

        halt_out = send('market_data_farm_disconnect', t=31)
        self.assertEqual(halt_out[0]['reason'], 'MARKET_DATA_FARM_DISCONNECTED')

        _, _, send2 = self._ready()
        rate_out = send2('rate_limit_exceeded', t=1)
        self.assertEqual(rate_out[0]['reason'], 'RATE_LIMIT_EXCEEDED')

    def test_outbound_pacer_reserves_cancel_headroom(self):
        pacer = OutboundPacer(market_data_lines=20, cancel_reserve=2)  # 10/s total, 8/s orders
        for i in range(8):
            self.assertTrue(pacer.try_send(100 + i, priority=PRIORITY_ORDER).admitted)
        blocked = pacer.try_send(110, priority=PRIORITY_ORDER)
        self.assertFalse(blocked.admitted)
        self.assertEqual(blocked.reason, 'OUTBOUND_RATE_CAP')
        # Cancels still admitted using reserved headroom!
        self.assertTrue(pacer.try_send(110, priority=PRIORITY_CANCEL).admitted)

    def test_historical_small_bar_pacer_weights_bid_ask_double(self):
        pacer = HistoricalBarPacer(max_per_10m=4, identical_cooldown_ms=15000, max_burst_2s=5)
        self.assertTrue(pacer.try_request(0, contract_key='SPY', what_to_show='BID_ASK', bar_size_seconds=5, signature='s1').admitted)
        # Identical cooldown
        cd = pacer.try_request(1000, contract_key='SPY', what_to_show='BID_ASK', bar_size_seconds=5, signature='s1')
        self.assertFalse(cd.admitted)
        self.assertEqual(cd.reason, 'IDENTICAL_REQUEST_COOLDOWN')
        # Second BID_ASK hits 4/4 weight; third blocked by 10m pacing.
        self.assertTrue(pacer.try_request(3000, contract_key='SPY', what_to_show='BID_ASK', bar_size_seconds=5, signature='s2').admitted)
        cap = pacer.try_request(6000, contract_key='SPY', what_to_show='TRADES', bar_size_seconds=5, signature='s3')
        self.assertFalse(cap.admitted)
        self.assertEqual(cap.reason, 'HISTORICAL_10M_PACING')

    def test_order_efficiency_monitor(self):
        mon = OrderEfficiencyMonitor(warn_ratio=15.0, hard_ratio=20.0, grace_actions=5)
        for _ in range(20):
            mon.record_action()
        self.assertEqual(mon.status()['state'], 'BREACH')
        mon.record_execution(2)
        self.assertEqual(mon.status()['state'], 'OK')


if __name__ == '__main__':
    unittest.main()
