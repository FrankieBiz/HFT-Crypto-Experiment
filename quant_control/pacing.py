"""IBKR outbound request pacing, small-bar cooldowns, and order-efficiency tracking."""

from collections import deque
from dataclasses import dataclass

from quant_core.serde import InputError, whole

PRIORITY_CANCEL = 0
PRIORITY_RECONCILE = 0
PRIORITY_ORDER = 1
PRIORITY_MARKET_DATA = 2


@dataclass(frozen=True)
class PacingDecision:
    admitted: bool
    reason: str
    wait_ms: int = 0


class OutboundPacer:
    """Rolling 1-second request-rate budget prioritizing cancels and reconciliation."""

    def __init__(self, *, market_data_lines=100, cancel_reserve=10):
        whole(market_data_lines, 'market_data_lines', minimum=2, maximum=10000)
        self.limit_per_second = market_data_lines // 2
        self.cancel_reserve = min(cancel_reserve, max(1, self.limit_per_second // 4))
        self.window = deque()

    def _prune(self, now_ms):
        floor = now_ms - 1000
        while self.window and self.window[0] <= floor:
            self.window.popleft()

    def try_send(self, now_ms, *, priority=PRIORITY_ORDER):
        whole(now_ms, 'now_ms', minimum=0)
        self._prune(now_ms)
        used = len(self.window)
        cap = self.limit_per_second if priority == PRIORITY_CANCEL else self.limit_per_second - self.cancel_reserve
        if used >= cap:
            oldest = self.window[0]
            wait_ms = max(1, oldest + 1000 - now_ms)
            return PacingDecision(False, 'OUTBOUND_RATE_CAP', wait_ms)
        self.window.append(now_ms)
        return PacingDecision(True, 'ADMITTED', 0)


class HistoricalBarPacer:
    """Enforces IBKR small-bar (<=30s) pacing: 60/10min, 6/2s per contract, 15s identical cooldown."""

    def __init__(self, *, max_per_10m=60, identical_cooldown_ms=15000, max_burst_2s=5):
        self.max_per_10m = max_per_10m
        self.identical_cooldown_ms = identical_cooldown_ms
        self.max_burst_2s = max_burst_2s
        self.ten_min_weights = deque()  # (time_ms, weight)
        self.last_identical = {}  # signature -> time_ms
        self.burst_by_contract = {}  # contract_key -> deque[time_ms]

    def try_request(self, now_ms, *, contract_key, what_to_show, bar_size_seconds,
                    signature):
        whole(now_ms, 'now_ms', minimum=0)
        if bar_size_seconds > 30:
            return PacingDecision(True, 'OUTSIDE_SMALL_BAR_RULE', 0)
        weight = 2 if what_to_show == 'BID_ASK' else 1
        cutoff_10m = now_ms - 600_000
        while self.ten_min_weights and self.ten_min_weights[0][0] <= cutoff_10m:
            self.ten_min_weights.popleft()
        total_weight = sum(w for _, w in self.ten_min_weights)
        if total_weight + weight > self.max_per_10m:
            wait = max(1, self.ten_min_weights[0][0] + 600_000 - now_ms)
            return PacingDecision(False, 'HISTORICAL_10M_PACING', wait)
        prev_ident = self.last_identical.get(signature)
        if prev_ident is not None and now_ms - prev_ident < self.identical_cooldown_ms:
            return PacingDecision(False, 'IDENTICAL_REQUEST_COOLDOWN',
                                  self.identical_cooldown_ms - (now_ms - prev_ident))
        burst = self.burst_by_contract.setdefault(contract_key, deque())
        cutoff_2s = now_ms - 2_000
        while burst and burst[0] <= cutoff_2s:
            burst.popleft()
        if len(burst) >= self.max_burst_2s:
            return PacingDecision(False, 'SAME_CONTRACT_2S_BURST', max(1, burst[0] + 2_000 - now_ms))
        for _ in range(weight):
            self.ten_min_weights.append((now_ms, 1))
        self.last_identical[signature] = now_ms
        burst.append(now_ms)
        return PacingDecision(True, 'ADMITTED', 0)


class OrderEfficiencyMonitor:
    """Track (submissions + cancels + modifies) / executions against IBKR's ~20:1 threshold."""

    def __init__(self, *, warn_ratio=15.0, hard_ratio=20.0, grace_actions=10):
        self.warn_ratio = warn_ratio
        self.hard_ratio = hard_ratio
        self.grace_actions = grace_actions
        self.actions = 0
        self.executions = 0

    def record_action(self):
        self.actions += 1

    def record_execution(self, count=1):
        whole(count, 'execution count')
        self.executions += count

    @property
    def ratio(self):
        return self.actions / max(1, self.executions)

    def status(self):
        r = self.ratio
        if self.actions <= self.grace_actions:
            return {'ratio': r, 'state': 'OK_GRACE'}
        if r >= self.hard_ratio:
            return {'ratio': r, 'state': 'BREACH'}
        if r >= self.warn_ratio:
            return {'ratio': r, 'state': 'WARNING'}
        return {'ratio': r, 'state': 'OK'}
