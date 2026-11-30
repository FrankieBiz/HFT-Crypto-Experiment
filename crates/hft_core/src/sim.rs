use std::collections::{BinaryHeap, HashSet, VecDeque};

use serde::{Deserialize, Serialize};

use crate::features::FeatureEngine;
use crate::risk::RiskGuard;
use crate::types::{
    notional_e8, BookState, FeeSchedule, OrderKind, Side, StreamId, TapeHeader, TickRecord,
    SCALE_I128,
};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SimConfig {
    pub feed_latency_ms: i64,
    pub order_latency_ms: i64,
    pub cancel_latency_ms: i64,
    pub taker_slippage_bps: f64,
    /// Fraction [0.0, 1.0] of unobserved L1 size reductions assumed to be cancellations AHEAD of us.
    /// 0.0 = strictly pessimistic (zero queue advancement from cancels); 1.0 = optimistic.
    pub cancel_ahead_ratio: f64,
    pub fees: FeeSchedule,
}

impl Default for SimConfig {
    fn default() -> Self {
        Self {
            feed_latency_ms: 5,
            order_latency_ms: 5,
            cancel_latency_ms: 5,
            taker_slippage_bps: 0.25,
            cancel_ahead_ratio: 0.0,
            fees: FeeSchedule {
                maker_bps: 0.0,
                taker_bps: 4.0,
            },
        }
    }
}

#[derive(Debug, Clone)]
pub enum ClientCommand {
    Submit {
        client_order_id: u64,
        side: Side,
        kind: OrderKind,
        price_e8: i64,
        qty_e8: i64,
    },
    Cancel {
        client_order_id: u64,
    },
    CancelAll,
}

#[derive(Debug, Clone)]
pub struct ActiveOrder {
    pub client_order_id: u64,
    pub side: Side,
    pub kind: OrderKind,
    pub price_e8: i64,
    pub qty_e8: i64,
    pub filled_e8: i64,
    pub qty_ahead_e8: i64,
    pub exchange_arrive_ms: i64,
    pub cancel_pending: bool,
    pub done: bool,
}

impl ActiveOrder {
    #[inline]
    pub fn remaining_e8(&self) -> i64 {
        (self.qty_e8 - self.filled_e8).max(0)
    }
}

#[derive(Debug, Clone)]
struct InboundMsg {
    arrive_ms: i64,
    seq: u64,
    cancel_all_cutoff_id: u64,
    cmd: ClientCommand,
}

impl PartialEq for InboundMsg {
    fn eq(&self, other: &Self) -> bool {
        self.arrive_ms == other.arrive_ms && self.seq == other.seq
    }
}
impl Eq for InboundMsg {}
impl PartialOrd for InboundMsg {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}
impl Ord for InboundMsg {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        (other.arrive_ms, other.seq).cmp(&(self.arrive_ms, self.seq))
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct FeedItem {
    client_rx_ms: i64,
    seq: u64,
    rec: TickRecord,
}
impl PartialOrd for FeedItem {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}
impl Ord for FeedItem {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        (other.client_rx_ms, other.seq).cmp(&(self.client_rx_ms, self.seq))
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FillNotice {
    pub ts_ms: i64,
    pub client_order_id: u64,
    pub side: Side,
    pub price_usd: f64,
    pub qty: f64,
    pub notional_usd: f64,
    pub fee_usd: f64,
    pub is_maker: bool,
    pub during_cancel_race: bool,
    pub position_after: f64,
    pub cash_usd: f64,
    pub equity_usd: f64,
    pub net_pnl_usd: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LiveSnapshot {
    pub ts_ms: i64,
    pub total_ticks: u64,
    pub client_decisions: u64,
    pub orders_submitted: u64,
    pub post_only_rejects: u64,
    pub risk_rejects: u64,
    pub cancels_sent: u64,
    pub fills_total: u64,
    pub maker_fills: u64,
    pub taker_fills: u64,
    pub cancel_race_fills: u64,
    pub target_bid: f64,
    pub target_ask: f64,
    pub target_mid: f64,
    pub spread_bps: f64,
    pub leader_mid: f64,
    pub position_qty: f64,
    pub position_notional_usd: f64,
    pub open_orders: usize,
    pub open_bid_px: Option<f64>,
    pub open_ask_px: Option<f64>,
    pub initial_capital_usd: f64,
    pub cash_usd: f64,
    pub equity_usd: f64,
    pub net_pnl_usd: f64,
    pub gross_pnl_usd: f64,
    pub total_fees_usd: f64,
    pub gross_volume_usd: f64,
    pub max_drawdown_usd: f64,
    pub halted: bool,
    pub halt_reason: Option<String>,
    pub journal_chain_hex: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct ClientReport {
    rx_ms: i64,
    seq: u64,
    client_order_id: u64,
    side: Side,
    price_e8: i64,
    delta_filled_e8: i64,
    terminal: bool,
}
impl PartialOrd for ClientReport {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}
impl Ord for ClientReport {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        (other.rx_ms, other.seq).cmp(&(self.rx_ms, self.seq))
    }
}

#[derive(Debug, Clone)]
struct MarkoutPending {
    due_500ms: i64,
    due_2s: i64,
    due_10s: i64,
    done_500: bool,
    done_2s: bool,
    side_sign: f64,
    entry_mid: f64,
    spread_cap_bps: f64,
    fee_bps: f64,
    notional_usd: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SimSummary {
    pub total_ticks: u64,
    pub client_decisions: u64,
    pub orders_submitted: u64,
    pub post_only_rejects: u64,
    pub risk_rejects: u64,
    pub cancels_sent: u64,
    pub fills_total: u64,
    pub maker_fills: u64,
    pub taker_fills: u64,
    pub cancel_race_fills: u64,
    pub round_trips_est: f64,
    pub trades_per_hour: f64,
    pub gross_volume_usd: f64,
    pub net_pnl_usd: f64,
    pub gross_pnl_usd: f64,
    pub total_fees_usd: f64,
    pub return_bps_on_capital: f64,
    pub max_drawdown_usd: f64,
    pub max_drawdown_pct: f64,
    pub sharpe_annualized_1min: f64,
    pub sortino_annualized_1min: f64,
    pub mean_spread_capture_bps: f64,
    pub mean_adverse_2s_bps: f64,
    pub mean_net_markout_500ms_bps: f64,
    pub mean_net_markout_2s_bps: f64,
    pub mean_net_markout_10s_bps: f64,
    pub avg_strategy_latency_ns: f64,
    pub p99_strategy_latency_ns: u64,
    pub final_inventory_e8: i64,
    pub halted: bool,
    pub halt_reason: Option<String>,
    pub journal_chain_hex: String,
    pub minute_pnl_usd: Vec<f64>,
    pub equity_curve_usd: Vec<f64>,
}

pub trait HftStrategy {
    fn on_tick(
        &mut self,
        now_ms: i64,
        rec: &TickRecord,
        features: &FeatureEngine,
        ctx: &StrategyContext<'_>,
        out_cmds: &mut Vec<ClientCommand>,
    );
}

pub struct StrategyContext<'a> {
    pub tick_size_e8: i64,
    pub lot_size_e8: i64,
    pub position_e8: i64,
    pub avg_entry_price_e8: i64,
    pub pos_age_ms: i64,
    pub cash_e8: i128,
    pub equity_usd: f64,
    pub client_open_orders: &'a [ClientOrderView],
    pub next_order_id: u64,
    pub halted: bool,
}

#[derive(Debug, Clone)]
pub struct ClientOrderView {
    pub client_order_id: u64,
    pub side: Side,
    pub price_e8: i64,
    pub qty_e8: i64,
    pub filled_e8: i64,
    pub created_ms: i64,
    pub cancel_sent: bool,
}

struct ClientTracker {
    orders: Vec<ClientOrderView>,
    client_position_e8: i64,
    client_avg_entry_e8: i64,
    client_pos_open_ms: i64,
    next_id: u64,
}

impl ClientTracker {
    fn new() -> Self {
        Self {
            orders: Vec::with_capacity(16),
            client_position_e8: 0,
            client_avg_entry_e8: 0,
            client_pos_open_ms: 0,
            next_id: 1,
        }
    }

    fn open_buy_qty_e8(&self) -> i64 {
        self.orders
            .iter()
            .filter(|o| o.side == Side::Buy)
            .map(|o| (o.qty_e8 - o.filled_e8).max(0))
            .sum()
    }

    fn open_sell_qty_e8(&self) -> i64 {
        self.orders
            .iter()
            .filter(|o| o.side == Side::Sell)
            .map(|o| (o.qty_e8 - o.filled_e8).max(0))
            .sum()
    }

    fn apply_report(&mut self, rep: &ClientReport) {
        if rep.delta_filled_e8 > 0 {
            let prev_pos = self.client_position_e8;
            let signed_delta = match rep.side {
                Side::Buy => rep.delta_filled_e8,
                Side::Sell => -rep.delta_filled_e8,
            };
            let new_pos = prev_pos + signed_delta;
            if new_pos == 0 {
                self.client_avg_entry_e8 = 0;
                self.client_pos_open_ms = 0;
            } else if prev_pos == 0 || (prev_pos > 0) != (new_pos > 0) {
                self.client_avg_entry_e8 = rep.price_e8;
                self.client_pos_open_ms = rep.rx_ms;
            } else if (prev_pos > 0 && signed_delta > 0) || (prev_pos < 0 && signed_delta < 0) {
                let prev_abs = prev_pos.abs() as i128;
                let d_abs = rep.delta_filled_e8 as i128;
                let tot = prev_abs + d_abs;
                if tot > 0 {
                    self.client_avg_entry_e8 =
                        ((prev_abs * self.client_avg_entry_e8 as i128 + d_abs * rep.price_e8 as i128) / tot)
                            as i64;
                }
            }
            self.client_position_e8 = new_pos;
        }
        if rep.terminal {
            self.orders.retain(|o| o.client_order_id != rep.client_order_id);
        } else if rep.delta_filled_e8 > 0 {
            if let Some(o) = self
                .orders
                .iter_mut()
                .find(|o| o.client_order_id == rep.client_order_id)
            {
                o.filled_e8 += rep.delta_filled_e8;
            }
        }
    }
}

pub struct ExchangeAccount {
    pub cash_e8: i128,
    pub position_e8: i64,
    pub total_fees_e8: i128,
    pub gross_volume_e8: i128,
    pub maker_fills: u64,
    pub taker_fills: u64,
    pub cancel_race_fills: u64,
    pub post_only_rejects: u64,
}

impl ExchangeAccount {
    pub fn new(initial_capital_usd: f64) -> Self {
        Self {
            cash_e8: (initial_capital_usd * (SCALE_I128 as f64)).round() as i128,
            position_e8: 0,
            total_fees_e8: 0,
            gross_volume_e8: 0,
            maker_fills: 0,
            taker_fills: 0,
            cancel_race_fills: 0,
            post_only_rejects: 0,
        }
    }

    #[inline]
    pub fn equity_e8(&self, book: &BookState) -> i128 {
        if !book.is_valid() || self.position_e8 == 0 {
            return self.cash_e8;
        }
        let mark_px = if self.position_e8 > 0 {
            book.bid_e8
        } else {
            book.ask_e8
        };
        let pos_val = (mark_px as i128 * self.position_e8 as i128) / SCALE_I128;
        self.cash_e8 + pos_val
    }

    #[inline]
    pub fn apply_fill(
        &mut self,
        side: Side,
        price_e8: i64,
        qty_e8: i64,
        is_maker: bool,
        fees: &FeeSchedule,
    ) -> i128 {
        let not_e8 = notional_e8(price_e8, qty_e8);
        let fee_e8 = fees.fee_e8(not_e8, is_maker);
        match side {
            Side::Buy => {
                self.cash_e8 -= not_e8 + fee_e8;
                self.position_e8 += qty_e8;
            }
            Side::Sell => {
                self.cash_e8 += not_e8 - fee_e8;
                self.position_e8 -= qty_e8;
            }
        }
        self.total_fees_e8 += fee_e8;
        self.gross_volume_e8 += not_e8;
        if is_maker {
            self.maker_fills += 1;
        } else {
            self.taker_fills += 1;
        }
        fee_e8
    }
}

pub struct SimEngine {
    header: TapeHeader,
    sim_cfg: SimConfig,
    risk_cfg: crate::risk::RiskConfig,
    collect_fills: bool,
    record_curves: bool,
    exchange_target_book: BookState,
    active_orders: Vec<ActiveOrder>,
    cancelled_in_flight: HashSet<u64>,
    active_cancel_all_cutoff_id: u64,
    inbound_heap: BinaryHeap<InboundMsg>,
    feed_heap: BinaryHeap<FeedItem>,
    report_heap: BinaryHeap<ClientReport>,
    client_features: FeatureEngine,
    client_tracker: ClientTracker,
    account: ExchangeAccount,
    risk: RiskGuard,
    msg_seq: u64,
    rep_seq: u64,
    feed_seq: u64,
    total_ticks: u64,
    orders_submitted: u64,
    cancels_sent: u64,
    client_decisions: u64,
    start_ts_ms: Option<i64>,
    last_ex_ts_ms: Option<i64>,
    last_now_ms: i64,
    strategy_latencies_ns: Vec<u64>,
    markout_queue: VecDeque<MarkoutPending>,
    w_spread_sum: f64,
    w_adv2s_sum: f64,
    w_m500_sum: f64,
    w_m2s_sum: f64,
    w_m10s_sum: f64,
    w_500_den: f64,
    w_2s_den: f64,
    w_10s_den: f64,
    w_fill_den: f64,
    minute_pnl_usd: Vec<f64>,
    equity_curve_usd: Vec<f64>,
    next_minute_ms: i64,
    prev_minute_eq: f64,
    eq_peak: f64,
    max_drawdown_usd: f64,
    fill_log: VecDeque<FillNotice>,
    cmd_buf: Vec<ClientCommand>,
}

impl SimEngine {
    pub fn new(
        header: TapeHeader,
        sim_cfg: SimConfig,
        risk_cfg: crate::risk::RiskConfig,
        collect_fills: bool,
    ) -> Self {
        let initial_cap = risk_cfg.initial_capital_usd;
        Self {
            header,
            sim_cfg,
            risk_cfg: risk_cfg.clone(),
            collect_fills,
            record_curves: !collect_fills,
            exchange_target_book: BookState::default(),
            active_orders: Vec::with_capacity(16),
            cancelled_in_flight: HashSet::with_capacity(64),
            active_cancel_all_cutoff_id: 0,
            inbound_heap: BinaryHeap::with_capacity(64),
            feed_heap: BinaryHeap::with_capacity(1024),
            report_heap: BinaryHeap::with_capacity(64),
            client_features: FeatureEngine::new(),
            client_tracker: ClientTracker::new(),
            account: ExchangeAccount::new(initial_cap),
            risk: RiskGuard::new(risk_cfg),
            msg_seq: 0,
            rep_seq: 0,
            feed_seq: 0,
            total_ticks: 0,
            orders_submitted: 0,
            cancels_sent: 0,
            client_decisions: 0,
            start_ts_ms: None,
            last_ex_ts_ms: None,
            last_now_ms: 0,
            strategy_latencies_ns: Vec::with_capacity(if collect_fills { 1_024 } else { 100_000 }),
            markout_queue: VecDeque::with_capacity(256),
            w_spread_sum: 0.0,
            w_adv2s_sum: 0.0,
            w_m500_sum: 0.0,
            w_m2s_sum: 0.0,
            w_m10s_sum: 0.0,
            w_500_den: 0.0,
            w_2s_den: 0.0,
            w_10s_den: 0.0,
            w_fill_den: 0.0,
            minute_pnl_usd: Vec::new(),
            equity_curve_usd: Vec::new(),
            next_minute_ms: 0,
            prev_minute_eq: initial_cap,
            eq_peak: initial_cap,
            max_drawdown_usd: 0.0,
            fill_log: VecDeque::with_capacity(64),
            cmd_buf: Vec::with_capacity(8),
        }
    }

    #[inline]
    fn next_internal_ms(&self) -> i64 {
        let next_in = self.inbound_heap.peek().map(|m| m.arrive_ms).unwrap_or(i64::MAX);
        let next_rp = self.report_heap.peek().map(|r| r.rx_ms).unwrap_or(i64::MAX);
        let next_fd = self.feed_heap.peek().map(|f| f.client_rx_ms).unwrap_or(i64::MAX);
        next_in.min(next_rp).min(next_fd)
    }

    #[inline]
    fn flush_minute_bars(&mut self, now_ms: i64) {
        if !self.record_curves {
            if self.next_minute_ms > 0 && now_ms >= self.next_minute_ms {
                let eq = (self.account.equity_e8(&self.exchange_target_book) as f64)
                    / (SCALE_I128 as f64);
                self.prev_minute_eq = eq;
                self.next_minute_ms = now_ms + 60_000;
            }
            return;
        }
        while self.next_minute_ms > 0 && now_ms >= self.next_minute_ms {
            let eq = (self.account.equity_e8(&self.exchange_target_book) as f64)
                / (SCALE_I128 as f64);
            self.minute_pnl_usd.push(eq - self.prev_minute_eq);
            self.equity_curve_usd.push(eq);
            self.prev_minute_eq = eq;
            self.next_minute_ms += 60_000;
        }
    }

    pub fn push_exchange_tick(&mut self, rec: TickRecord) {
        let now_ms = rec.ts_engine_ms;
        if self.start_ts_ms.is_none() {
            self.start_ts_ms = Some(now_ms);
            self.next_minute_ms = now_ms + 60_000;
        }
        self.last_ex_ts_ms = Some(now_ms);
        self.last_now_ms = self.last_now_ms.max(now_ms);
        self.total_ticks += 1;
        self.flush_minute_bars(now_ms);

        let initial_cap = self.risk_cfg.initial_capital_usd;
        if rec.stream_id == StreamId::TargetQuote {
            let new_book = BookState {
                bid_e8: rec.price_a_e8,
                bid_qty_e8: rec.qty_a_e8,
                ask_e8: rec.price_b_e8,
                ask_qty_e8: rec.qty_b_e8,
                ts_engine_ms: rec.ts_engine_ms,
                ts_feed_ms: rec.ts_feed_ms,
                update_id: rec.seq_id,
            };
            if new_book.is_valid() {
                process_quote_fills(
                    now_ms,
                    &new_book,
                    &self.exchange_target_book,
                    &self.sim_cfg,
                    initial_cap,
                    &mut self.active_orders,
                    &mut self.account,
                    &mut self.report_heap,
                    &mut self.rep_seq,
                    &mut self.risk,
                    &mut self.markout_queue,
                    &mut self.w_spread_sum,
                    &mut self.w_fill_den,
                    if self.collect_fills { Some(&mut self.fill_log) } else { None },
                );
                self.exchange_target_book = new_book;
                update_markouts(
                    now_ms,
                    new_book.mid_f64(),
                    &mut self.markout_queue,
                    &mut self.w_adv2s_sum,
                    &mut self.w_m500_sum,
                    &mut self.w_m2s_sum,
                    &mut self.w_m10s_sum,
                    &mut self.w_500_den,
                    &mut self.w_2s_den,
                    &mut self.w_10s_den,
                );
            }
        } else if rec.stream_id == StreamId::TargetTrade {
            process_trade_fills(
                now_ms,
                &rec,
                &self.exchange_target_book,
                &self.sim_cfg,
                initial_cap,
                &mut self.active_orders,
                &mut self.account,
                &mut self.report_heap,
                &mut self.rep_seq,
                &mut self.risk,
                &mut self.markout_queue,
                &mut self.w_spread_sum,
                &mut self.w_fill_den,
                if self.collect_fills { Some(&mut self.fill_log) } else { None },
            );
        }

        self.feed_heap.push(FeedItem {
            client_rx_ms: rec.ts_feed_ms + self.sim_cfg.feed_latency_ms,
            seq: self.feed_seq,
            rec,
        });
        self.feed_seq += 1;
    }

    pub fn advance_before<S: HftStrategy>(&mut self, limit_ms: i64, strategy: &mut S) {
        loop {
            let now_ms = self.next_internal_ms();
            if now_ms >= limit_ms || now_ms == i64::MAX {
                break;
            }
            self.step_internal_at(now_ms, strategy);
        }
    }

    pub fn advance_inclusive<S: HftStrategy>(&mut self, limit_ms: i64, strategy: &mut S) {
        loop {
            let now_ms = self.next_internal_ms();
            if now_ms > limit_ms || now_ms == i64::MAX {
                break;
            }
            self.step_internal_at(now_ms, strategy);
        }
    }

    pub fn step_live_tick<S: HftStrategy>(&mut self, mut rec: TickRecord, strategy: &mut S) {
        let base_ts = self.last_ex_ts_ms.unwrap_or(rec.ts_engine_ms);
        rec.ts_engine_ms = rec.ts_engine_ms.max(base_ts);
        rec.ts_feed_ms = rec.ts_feed_ms.max(rec.ts_engine_ms);
        self.advance_before(rec.ts_engine_ms, strategy);
        self.push_exchange_tick(rec);
        self.advance_inclusive(rec.ts_engine_ms, strategy);
    }

    pub fn drain_fills(&mut self) -> Vec<FillNotice> {
        self.fill_log.drain(..).collect()
    }

    pub fn snapshot(&self) -> LiveSnapshot {
        let initial_cap = self.risk_cfg.initial_capital_usd;
        let cash_usd = (self.account.cash_e8 as f64) / (SCALE_I128 as f64);
        let equity_usd =
            (self.account.equity_e8(&self.exchange_target_book) as f64) / (SCALE_I128 as f64);
        let net_pnl_usd = equity_usd - initial_cap;
        let total_fees_usd = (self.account.total_fees_e8 as f64) / (SCALE_I128 as f64);
        let gross_pnl_usd = net_pnl_usd + total_fees_usd;
        let gross_volume_usd = (self.account.gross_volume_e8 as f64) / (SCALE_I128 as f64);
        let fills_total = self.account.maker_fills + self.account.taker_fills;
        let pos_qty = (self.account.position_e8 as f64) / 1e8;
        let target_mid = if self.exchange_target_book.is_valid() {
            self.exchange_target_book.mid_f64()
        } else {
            0.0
        };
        let leader_book = self.client_features.leader_book();
        let leader_mid = if leader_book.is_valid() {
            leader_book.mid_f64()
        } else {
            0.0
        };
        let open_bid_px = self
            .active_orders
            .iter()
            .filter(|o| !o.done && o.side == Side::Buy)
            .map(|o| (o.price_e8 as f64) / 1e8)
            .reduce(f64::max);
        let open_ask_px = self
            .active_orders
            .iter()
            .filter(|o| !o.done && o.side == Side::Sell)
            .map(|o| (o.price_e8 as f64) / 1e8)
            .reduce(f64::min);

        LiveSnapshot {
            ts_ms: self.last_now_ms,
            total_ticks: self.total_ticks,
            client_decisions: self.client_decisions,
            orders_submitted: self.orders_submitted,
            post_only_rejects: self.account.post_only_rejects,
            risk_rejects: self.risk.orders_rejected,
            cancels_sent: self.cancels_sent,
            fills_total,
            maker_fills: self.account.maker_fills,
            taker_fills: self.account.taker_fills,
            cancel_race_fills: self.account.cancel_race_fills,
            target_bid: (self.exchange_target_book.bid_e8 as f64) / 1e8,
            target_ask: (self.exchange_target_book.ask_e8 as f64) / 1e8,
            target_mid,
            spread_bps: self.exchange_target_book.spread_bps(),
            leader_mid,
            position_qty: pos_qty,
            position_notional_usd: pos_qty * target_mid,
            open_orders: self.active_orders.iter().filter(|o| !o.done).count(),
            open_bid_px,
            open_ask_px,
            initial_capital_usd: initial_cap,
            cash_usd,
            equity_usd,
            net_pnl_usd,
            gross_pnl_usd,
            total_fees_usd,
            gross_volume_usd,
            max_drawdown_usd: self.max_drawdown_usd,
            halted: self.risk.halted,
            halt_reason: self.risk.halt_reason.clone(),
            journal_chain_hex: self.risk.journal.chain_hex.clone(),
        }
    }

    fn step_internal_at<S: HftStrategy>(&mut self, now_ms: i64, strategy: &mut S) {
        self.last_now_ms = self.last_now_ms.max(now_ms);
        self.flush_minute_bars(now_ms);
        let initial_cap = self.risk_cfg.initial_capital_usd;

        // 2. Inbound orders/cancels arriving at matching engine at now_ms
        while let Some(top) = self.inbound_heap.peek() {
            if top.arrive_ms > now_ms {
                break;
            }
            let msg = self.inbound_heap.pop().unwrap();
            match msg.cmd {
                ClientCommand::Cancel { client_order_id } => {
                    let mut found = false;
                    for o in &mut self.active_orders {
                        if o.client_order_id == client_order_id && !o.done {
                            o.done = true;
                            found = true;
                            self.rep_seq += 1;
                            self.report_heap.push(ClientReport {
                                rx_ms: now_ms + self.sim_cfg.feed_latency_ms,
                                seq: self.rep_seq,
                                client_order_id,
                                side: o.side,
                                price_e8: 0,
                                delta_filled_e8: 0,
                                terminal: true,
                            });
                        }
                    }
                    if !found {
                        self.cancelled_in_flight.insert(client_order_id);
                    }
                }
                ClientCommand::CancelAll => {
                    self.active_cancel_all_cutoff_id =
                        self.active_cancel_all_cutoff_id.max(msg.cancel_all_cutoff_id);
                    for o in &mut self.active_orders {
                        if !o.done && o.client_order_id < msg.cancel_all_cutoff_id {
                            o.done = true;
                            self.rep_seq += 1;
                            self.report_heap.push(ClientReport {
                                rx_ms: now_ms + self.sim_cfg.feed_latency_ms,
                                seq: self.rep_seq,
                                client_order_id: o.client_order_id,
                                side: o.side,
                                price_e8: 0,
                                delta_filled_e8: 0,
                                terminal: true,
                            });
                        }
                    }
                }
                ClientCommand::Submit {
                    client_order_id,
                    side,
                    kind,
                    price_e8,
                    qty_e8,
                } => {
                    if client_order_id < self.active_cancel_all_cutoff_id
                        || self.cancelled_in_flight.remove(&client_order_id)
                    {
                        self.rep_seq += 1;
                        self.report_heap.push(ClientReport {
                            rx_ms: now_ms + self.sim_cfg.feed_latency_ms,
                            seq: self.rep_seq,
                            client_order_id,
                            side,
                            price_e8: 0,
                            delta_filled_e8: 0,
                            terminal: true,
                        });
                        continue;
                    }
                    if !self.exchange_target_book.is_valid() {
                        self.account.post_only_rejects += 1;
                        self.rep_seq += 1;
                        self.report_heap.push(ClientReport {
                            rx_ms: now_ms + self.sim_cfg.feed_latency_ms,
                            seq: self.rep_seq,
                            client_order_id,
                            side,
                            price_e8: 0,
                            delta_filled_e8: 0,
                            terminal: true,
                        });
                        continue;
                    }
                    match kind {
                        OrderKind::IocTaker => {
                            let (exec_px_e8, avail_qty_e8) = match side {
                                Side::Buy => {
                                    let slip = (self.exchange_target_book.ask_e8 as f64
                                        * self.sim_cfg.taker_slippage_bps
                                        * 1e-4)
                                        .round() as i64;
                                    (
                                        self.exchange_target_book.ask_e8 + slip,
                                        self.exchange_target_book.ask_qty_e8,
                                    )
                                }
                                Side::Sell => {
                                    let slip = (self.exchange_target_book.bid_e8 as f64
                                        * self.sim_cfg.taker_slippage_bps
                                        * 1e-4)
                                        .round() as i64;
                                    (
                                        (self.exchange_target_book.bid_e8 - slip).max(1),
                                        self.exchange_target_book.bid_qty_e8,
                                    )
                                }
                            };
                            let crossable = match side {
                                Side::Buy => {
                                    exec_px_e8 <= price_e8
                                        || price_e8 >= self.exchange_target_book.ask_e8
                                }
                                Side::Sell => {
                                    exec_px_e8 >= price_e8
                                        || price_e8 <= self.exchange_target_book.bid_e8
                                }
                            };
                            let fill_qty = if crossable {
                                qty_e8.min(avail_qty_e8)
                            } else {
                                0
                            };
                            if fill_qty > 0 {
                                record_fill(
                                    now_ms,
                                    client_order_id,
                                    side,
                                    exec_px_e8,
                                    fill_qty,
                                    false,
                                    false,
                                    &self.exchange_target_book,
                                    &self.sim_cfg,
                                    initial_cap,
                                    &mut self.account,
                                    &mut self.risk,
                                    &mut self.markout_queue,
                                    &mut self.w_spread_sum,
                                    &mut self.w_fill_den,
                                    if self.collect_fills {
                                        Some(&mut self.fill_log)
                                    } else {
                                        None
                                    },
                                );
                            }
                            self.rep_seq += 1;
                            self.report_heap.push(ClientReport {
                                rx_ms: now_ms + self.sim_cfg.feed_latency_ms,
                                seq: self.rep_seq,
                                client_order_id,
                                side,
                                price_e8: exec_px_e8,
                                delta_filled_e8: fill_qty,
                                terminal: true,
                            });
                        }
                        OrderKind::PostOnlyLimit => {
                            let crosses = match side {
                                Side::Buy => price_e8 >= self.exchange_target_book.ask_e8,
                                Side::Sell => price_e8 <= self.exchange_target_book.bid_e8,
                            };
                            if crosses {
                                self.account.post_only_rejects += 1;
                                self.rep_seq += 1;
                                self.report_heap.push(ClientReport {
                                    rx_ms: now_ms + self.sim_cfg.feed_latency_ms,
                                    seq: self.rep_seq,
                                    client_order_id,
                                    side,
                                    price_e8: 0,
                                    delta_filled_e8: 0,
                                    terminal: true,
                                });
                                continue;
                            }
                            let qty_ahead_e8 = match side {
                                Side::Buy => {
                                    if price_e8 > self.exchange_target_book.bid_e8 {
                                        0
                                    } else {
                                        self.exchange_target_book.bid_qty_e8
                                    }
                                }
                                Side::Sell => {
                                    if price_e8 < self.exchange_target_book.ask_e8 {
                                        0
                                    } else {
                                        self.exchange_target_book.ask_qty_e8
                                    }
                                }
                            };
                            let cancel_pending = self
                                .client_tracker
                                .orders
                                .iter()
                                .find(|o| o.client_order_id == client_order_id)
                                .map(|o| o.cancel_sent)
                                .unwrap_or(false);
                            self.active_orders.push(ActiveOrder {
                                client_order_id,
                                side,
                                kind,
                                price_e8,
                                qty_e8,
                                filled_e8: 0,
                                qty_ahead_e8,
                                exchange_arrive_ms: now_ms,
                                cancel_pending,
                                done: false,
                            });
                        }
                    }
                }
            }
            self.active_orders.retain(|o| !o.done);
        }

        // 3. Deliver execution/cancel reports to client after feed latency
        while let Some(top) = self.report_heap.peek() {
            if top.rx_ms > now_ms {
                break;
            }
            let rep = self.report_heap.pop().unwrap();
            self.client_tracker.apply_report(&rep);
        }

        // Check drawdown & hard kill-switch on exchange equity
        let eq_now_usd =
            (self.account.equity_e8(&self.exchange_target_book) as f64) / (SCALE_I128 as f64);
        if eq_now_usd > self.eq_peak {
            self.eq_peak = eq_now_usd;
        }
        self.max_drawdown_usd = self.max_drawdown_usd.max(self.eq_peak - eq_now_usd);
        if self.risk.update_equity_and_check_loss(now_ms, eq_now_usd) {
            let cutoff = self.client_tracker.next_id;
            for co in &mut self.client_tracker.orders {
                co.cancel_sent = true;
            }
            for ao in &mut self.active_orders {
                ao.cancel_pending = true;
            }
            self.msg_seq += 1;
            self.inbound_heap.push(InboundMsg {
                arrive_ms: now_ms + self.sim_cfg.cancel_latency_ms,
                seq: self.msg_seq,
                cancel_all_cutoff_id: cutoff,
                cmd: ClientCommand::CancelAll,
            });
            if self.account.position_e8 != 0 {
                let flat_side = if self.account.position_e8 > 0 {
                    Side::Sell
                } else {
                    Side::Buy
                };
                let flat_px = if flat_side == Side::Sell {
                    self.exchange_target_book.bid_e8
                } else {
                    self.exchange_target_book.ask_e8
                };
                if flat_px > 0 {
                    let id = self.client_tracker.next_id;
                    self.client_tracker.next_id += 1;
                    self.msg_seq += 1;
                    self.inbound_heap.push(InboundMsg {
                        arrive_ms: now_ms + self.sim_cfg.order_latency_ms,
                        seq: self.msg_seq,
                        cancel_all_cutoff_id: 0,
                        cmd: ClientCommand::Submit {
                            client_order_id: id,
                            side: flat_side,
                            kind: OrderKind::IocTaker,
                            price_e8: flat_px,
                            qty_e8: self.account.position_e8.abs(),
                        },
                    });
                }
            }
        }

        // 4. Client feed events delivered at now_ms
        while let Some(top) = self.feed_heap.peek() {
            if top.client_rx_ms > now_ms {
                break;
            }
            let item = self.feed_heap.pop().unwrap();
            let rec = &item.rec;
            self.client_features.on_event(rec);

            let t0 = std::time::Instant::now();
            self.client_decisions += 1;
            let pos_age_ms = if self.client_tracker.client_position_e8 != 0
                && self.client_tracker.client_pos_open_ms > 0
            {
                (now_ms - self.client_tracker.client_pos_open_ms).max(0)
            } else {
                0
            };
            let ctx = StrategyContext {
                tick_size_e8: self.header.tick_size_e8,
                lot_size_e8: self.header.lot_size_e8,
                position_e8: self.client_tracker.client_position_e8,
                avg_entry_price_e8: self.client_tracker.client_avg_entry_e8,
                pos_age_ms,
                cash_e8: self.account.cash_e8,
                equity_usd: eq_now_usd,
                client_open_orders: &self.client_tracker.orders,
                next_order_id: self.client_tracker.next_id,
                halted: self.risk.halted,
            };
            self.cmd_buf.clear();
            strategy.on_tick(now_ms, rec, &self.client_features, &ctx, &mut self.cmd_buf);
            let elapsed_ns = t0.elapsed().as_nanos() as u64;
            if self.strategy_latencies_ns.len() < 200_000 {
                self.strategy_latencies_ns.push(elapsed_ns);
            }

            for cmd in self.cmd_buf.drain(..) {
                match cmd {
                    ClientCommand::Cancel { client_order_id } => {
                        if let Some(co) = self
                            .client_tracker
                            .orders
                            .iter_mut()
                            .find(|o| o.client_order_id == client_order_id)
                        {
                            if !co.cancel_sent {
                                co.cancel_sent = true;
                                self.cancels_sent += 1;
                                if let Some(ao) = self
                                    .active_orders
                                    .iter_mut()
                                    .find(|o| o.client_order_id == client_order_id)
                                {
                                    ao.cancel_pending = true;
                                }
                                self.msg_seq += 1;
                                self.inbound_heap.push(InboundMsg {
                                    arrive_ms: now_ms + self.sim_cfg.cancel_latency_ms,
                                    seq: self.msg_seq,
                                    cancel_all_cutoff_id: 0,
                                    cmd: ClientCommand::Cancel { client_order_id },
                                });
                            }
                        }
                    }
                    ClientCommand::CancelAll => {
                        let cutoff = self.client_tracker.next_id;
                        for co in &mut self.client_tracker.orders {
                            co.cancel_sent = true;
                        }
                        for ao in &mut self.active_orders {
                            ao.cancel_pending = true;
                        }
                        self.cancels_sent += 1;
                        self.msg_seq += 1;
                        self.inbound_heap.push(InboundMsg {
                            arrive_ms: now_ms + self.sim_cfg.cancel_latency_ms,
                            seq: self.msg_seq,
                            cancel_all_cutoff_id: cutoff,
                            cmd: ClientCommand::CancelAll,
                        });
                    }
                    ClientCommand::Submit {
                        client_order_id: _,
                        side,
                        kind,
                        price_e8,
                        qty_e8,
                    } => {
                        let open_b = self.client_tracker.open_buy_qty_e8();
                        let open_s = self.client_tracker.open_sell_qty_e8();
                        if self
                            .risk
                            .check_order(
                                now_ms,
                                side,
                                kind,
                                price_e8,
                                qty_e8,
                                self.client_tracker.client_position_e8,
                                open_b,
                                open_s,
                                self.client_features.target_book(),
                                self.client_features.leader_book(),
                                true,
                            )
                            .is_ok()
                        {
                            let id = self.client_tracker.next_id;
                            self.client_tracker.next_id += 1;
                            self.orders_submitted += 1;
                            self.client_tracker.orders.push(ClientOrderView {
                                client_order_id: id,
                                side,
                                price_e8,
                                qty_e8,
                                filled_e8: 0,
                                created_ms: now_ms,
                                cancel_sent: false,
                            });
                            self.msg_seq += 1;
                            self.inbound_heap.push(InboundMsg {
                                arrive_ms: now_ms + self.sim_cfg.order_latency_ms,
                                seq: self.msg_seq,
                                cancel_all_cutoff_id: 0,
                                cmd: ClientCommand::Submit {
                                    client_order_id: id,
                                    side,
                                    kind,
                                    price_e8,
                                    qty_e8,
                                },
                            });
                        }
                    }
                }
            }
        }
    }

    pub fn finalize<S: HftStrategy>(mut self, strategy: &mut S) -> SimSummary {
        self.advance_inclusive(i64::MAX, strategy);

        let final_inv = self.account.position_e8;
        if final_inv != 0 && self.exchange_target_book.is_valid() {
            let side = if final_inv > 0 { Side::Sell } else { Side::Buy };
            let base_px = if side == Side::Sell {
                self.exchange_target_book.bid_e8
            } else {
                self.exchange_target_book.ask_e8
            };
            let slip = (base_px as f64 * self.sim_cfg.taker_slippage_bps * 1e-4).round() as i64;
            let exec_px = if side == Side::Sell {
                (base_px - slip).max(1)
            } else {
                base_px + slip
            };
            self.account
                .apply_fill(side, exec_px, final_inv.abs(), false, &self.sim_cfg.fees);
        }

        let final_eq_usd = (self.account.cash_e8 as f64) / (SCALE_I128 as f64);
        if self.total_ticks > 0 {
            self.minute_pnl_usd.push(final_eq_usd - self.prev_minute_eq);
            self.equity_curve_usd.push(final_eq_usd);
        }
        let net_pnl_usd = final_eq_usd - self.risk_cfg.initial_capital_usd;
        let total_fees_usd = (self.account.total_fees_e8 as f64) / (SCALE_I128 as f64);
        let gross_pnl_usd = net_pnl_usd + total_fees_usd;
        let gross_volume_usd = (self.account.gross_volume_e8 as f64) / (SCALE_I128 as f64);
        let hours = ((self.header.end_ts_ms - self.header.start_ts_ms).max(1) as f64) / 3_600_000.0;
        let fills_total = self.account.maker_fills + self.account.taker_fills;

        let (sharpe, sortino) = minute_sharpe_sortino(&self.minute_pnl_usd);

        self.strategy_latencies_ns.sort_unstable();
        let avg_ns = if self.strategy_latencies_ns.is_empty() {
            0.0
        } else {
            self.strategy_latencies_ns.iter().sum::<u64>() as f64
                / self.strategy_latencies_ns.len() as f64
        };
        let p99_ns = if self.strategy_latencies_ns.is_empty() {
            0
        } else {
            self.strategy_latencies_ns[(self.strategy_latencies_ns.len() * 99) / 100]
        };

        SimSummary {
            total_ticks: self.total_ticks,
            client_decisions: self.client_decisions,
            orders_submitted: self.orders_submitted,
            post_only_rejects: self.account.post_only_rejects,
            risk_rejects: self.risk.orders_rejected,
            cancels_sent: self.cancels_sent,
            fills_total,
            maker_fills: self.account.maker_fills,
            taker_fills: self.account.taker_fills,
            cancel_race_fills: self.account.cancel_race_fills,
            round_trips_est: fills_total as f64 / 2.0,
            trades_per_hour: fills_total as f64 / hours,
            gross_volume_usd,
            net_pnl_usd,
            gross_pnl_usd,
            total_fees_usd,
            return_bps_on_capital: (net_pnl_usd / self.risk_cfg.initial_capital_usd) * 10_000.0,
            max_drawdown_usd: self.max_drawdown_usd,
            max_drawdown_pct: (self.max_drawdown_usd / self.risk_cfg.initial_capital_usd) * 100.0,
            sharpe_annualized_1min: sharpe,
            sortino_annualized_1min: sortino,
            mean_spread_capture_bps: safe_div(self.w_spread_sum, self.w_fill_den),
            mean_adverse_2s_bps: safe_div(self.w_adv2s_sum, self.w_2s_den),
            mean_net_markout_500ms_bps: safe_div(self.w_m500_sum, self.w_500_den),
            mean_net_markout_2s_bps: safe_div(self.w_m2s_sum, self.w_2s_den),
            mean_net_markout_10s_bps: safe_div(self.w_m10s_sum, self.w_10s_den),
            avg_strategy_latency_ns: avg_ns,
            p99_strategy_latency_ns: p99_ns,
            final_inventory_e8: final_inv,
            halted: self.risk.halted,
            halt_reason: self.risk.halt_reason,
            journal_chain_hex: self.risk.journal.chain_hex,
            minute_pnl_usd: self.minute_pnl_usd,
            equity_curve_usd: self.equity_curve_usd,
        }
    }
}

pub fn run_simulation<S: HftStrategy>(
    header: &TapeHeader,
    records: &[TickRecord],
    sim_cfg: &SimConfig,
    risk_cfg: &crate::risk::RiskConfig,
    strategy: &mut S,
) -> SimSummary {
    let mut engine = SimEngine::new(header.clone(), sim_cfg.clone(), risk_cfg.clone(), false);
    let mut i = 0usize;
    while i < records.len() {
        let ts = records[i].ts_engine_ms;
        engine.advance_before(ts, strategy);
        while i < records.len() && records[i].ts_engine_ms == ts {
            engine.push_exchange_tick(records[i]);
            i += 1;
        }
        engine.advance_inclusive(ts, strategy);
    }
    engine.finalize(strategy)
}

#[inline]
fn safe_div(num: f64, den: f64) -> f64 {
    if den > 1e-12 {
        num / den
    } else {
        0.0
    }
}

fn minute_sharpe_sortino(pnls: &[f64]) -> (f64, f64) {
    if pnls.len() < 2 {
        return (0.0, 0.0);
    }
    let n = pnls.len() as f64;
    let mean = pnls.iter().sum::<f64>() / n;
    let var = pnls.iter().map(|x| (x - mean) * (x - mean)).sum::<f64>() / (n - 1.0);
    let std = var.sqrt();
    let down_var = pnls
        .iter()
        .map(|x| if *x < 0.0 { x * x } else { 0.0 })
        .sum::<f64>()
        / n;
    let down_std = down_var.sqrt();
    let ann = (525_600.0_f64).sqrt();
    let sharpe = if std > 1e-12 {
        (mean / std) * ann
    } else {
        0.0
    };
    let sortino = if down_std > 1e-12 {
        (mean / down_std) * ann
    } else {
        0.0
    };
    (sharpe, sortino)
}

#[allow(clippy::too_many_arguments)]
fn record_fill(
    now_ms: i64,
    client_order_id: u64,
    side: Side,
    price_e8: i64,
    qty_e8: i64,
    is_maker: bool,
    during_cancel_race: bool,
    book: &BookState,
    sim_cfg: &SimConfig,
    initial_capital_usd: f64,
    account: &mut ExchangeAccount,
    risk: &mut RiskGuard,
    markout_queue: &mut VecDeque<MarkoutPending>,
    w_spread_sum: &mut f64,
    w_fill_den: &mut f64,
    fill_sink: Option<&mut VecDeque<FillNotice>>,
) {
    let fee_e8 = account.apply_fill(side, price_e8, qty_e8, is_maker, &sim_cfg.fees);
    if during_cancel_race {
        account.cancel_race_fills += 1;
    }
    let not_usd = (notional_e8(price_e8, qty_e8) as f64) / (SCALE_I128 as f64);
    let mid = book.mid_f64().max(1e-9);
    let px = (price_e8 as f64) / 1e8;
    let side_sign = side.sign() as f64;
    let spread_cap_bps = side_sign * ((mid - px) / mid) * 10_000.0;
    let fee_usd = (fee_e8 as f64) / (SCALE_I128 as f64);
    let fee_bps = (fee_usd / not_usd.max(1e-9)) * 10_000.0;

    *w_spread_sum += spread_cap_bps * not_usd;
    *w_fill_den += not_usd;

    if let Some(sink) = fill_sink {
        while sink.len() >= 10_000 {
            sink.pop_front();
        }
        let cash_usd = (account.cash_e8 as f64) / (SCALE_I128 as f64);
        let equity_usd = (account.equity_e8(book) as f64) / (SCALE_I128 as f64);
        sink.push_back(FillNotice {
            ts_ms: now_ms,
            client_order_id,
            side,
            price_usd: px,
            qty: (qty_e8 as f64) / 1e8,
            notional_usd: not_usd,
            fee_usd,
            is_maker,
            during_cancel_race,
            position_after: (account.position_e8 as f64) / 1e8,
            cash_usd,
            equity_usd,
            net_pnl_usd: equity_usd - initial_capital_usd,
        });
    }

    markout_queue.push_back(MarkoutPending {
        due_500ms: now_ms + 500,
        due_2s: now_ms + 2_000,
        due_10s: now_ms + 10_000,
        done_500: false,
        done_2s: false,
        side_sign,
        entry_mid: mid,
        spread_cap_bps,
        fee_bps,
        notional_usd: not_usd,
    });
    risk.journal.record(
        now_ms,
        if is_maker { "FILL_MAKER" } else { "FILL_TAKER" },
        &format!("id={client_order_id},px={price_e8},qty={qty_e8}"),
    );
}

#[allow(clippy::too_many_arguments)]
fn update_markouts(
    now_ms: i64,
    current_mid: f64,
    markout_queue: &mut VecDeque<MarkoutPending>,
    w_adv2s_sum: &mut f64,
    w_m500_sum: &mut f64,
    w_m2s_sum: &mut f64,
    w_m10s_sum: &mut f64,
    w_500_den: &mut f64,
    w_2s_den: &mut f64,
    w_10s_den: &mut f64,
) {
    if current_mid <= 0.0 {
        return;
    }
    for m in markout_queue.iter_mut() {
        let adv_bps = m.side_sign * ((current_mid - m.entry_mid) / m.entry_mid) * 10_000.0;
        let net_bps = m.spread_cap_bps + adv_bps - m.fee_bps;
        if !m.done_500 && now_ms >= m.due_500ms {
            m.done_500 = true;
            *w_m500_sum += net_bps * m.notional_usd;
            *w_500_den += m.notional_usd;
        }
        if !m.done_2s && now_ms >= m.due_2s {
            m.done_2s = true;
            *w_adv2s_sum += adv_bps * m.notional_usd;
            *w_m2s_sum += net_bps * m.notional_usd;
            *w_2s_den += m.notional_usd;
        }
        if now_ms >= m.due_10s {
            *w_m10s_sum += net_bps * m.notional_usd;
            *w_10s_den += m.notional_usd;
            m.due_10s = i64::MAX;
        }
    }
    while let Some(front) = markout_queue.front() {
        if front.due_10s == i64::MAX {
            markout_queue.pop_front();
        } else {
            break;
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn process_quote_fills(
    now_ms: i64,
    new_book: &BookState,
    prev_book: &BookState,
    sim_cfg: &SimConfig,
    initial_capital_usd: f64,
    active_orders: &mut Vec<ActiveOrder>,
    account: &mut ExchangeAccount,
    report_heap: &mut BinaryHeap<ClientReport>,
    rep_seq: &mut u64,
    risk: &mut RiskGuard,
    markout_queue: &mut VecDeque<MarkoutPending>,
    w_spread_sum: &mut f64,
    w_fill_den: &mut f64,
    mut fill_sink: Option<&mut VecDeque<FillNotice>>,
) {
    for o in active_orders.iter_mut() {
        if o.done || o.remaining_e8() <= 0 {
            o.done = true;
            continue;
        }
        // Only opposite-side spread cross proves our resting limit must have filled without a trade print.
        let crossed_through = match o.side {
            Side::Buy => new_book.ask_e8 <= o.price_e8,
            Side::Sell => new_book.bid_e8 >= o.price_e8,
        };
        if crossed_through {
            let rem = o.remaining_e8();
            o.filled_e8 += rem;
            o.done = true;
            let fill_book = if prev_book.is_valid() { prev_book } else { new_book };
            record_fill(
                now_ms,
                o.client_order_id,
                o.side,
                o.price_e8,
                rem,
                true,
                o.cancel_pending,
                fill_book,
                sim_cfg,
                initial_capital_usd,
                account,
                risk,
                markout_queue,
                w_spread_sum,
                w_fill_den,
                fill_sink.as_deref_mut(),
            );
            *rep_seq += 1;
            report_heap.push(ClientReport {
                rx_ms: now_ms + sim_cfg.feed_latency_ms,
                seq: *rep_seq,
                client_order_id: o.client_order_id,
                side: o.side,
                price_e8: o.price_e8,
                delta_filled_e8: rem,
                terminal: true,
            });
        } else if sim_cfg.cancel_ahead_ratio > 0.0 && o.qty_ahead_e8 > 0 {
            let at_best_shrink = match o.side {
                Side::Buy if new_book.bid_e8 == o.price_e8 => {
                    (o.qty_ahead_e8 - new_book.bid_qty_e8).max(0)
                }
                Side::Sell if new_book.ask_e8 == o.price_e8 => {
                    (o.qty_ahead_e8 - new_book.ask_qty_e8).max(0)
                }
                _ => 0,
            };
            if at_best_shrink > 0 {
                let credit = ((at_best_shrink as f64) * sim_cfg.cancel_ahead_ratio).round() as i64;
                o.qty_ahead_e8 = (o.qty_ahead_e8 - credit).max(0);
            }
        }
    }
    active_orders.retain(|o| !o.done);
}

#[allow(clippy::too_many_arguments)]
fn process_trade_fills(
    now_ms: i64,
    trade: &TickRecord,
    exchange_book: &BookState,
    sim_cfg: &SimConfig,
    initial_capital_usd: f64,
    active_orders: &mut Vec<ActiveOrder>,
    account: &mut ExchangeAccount,
    report_heap: &mut BinaryHeap<ClientReport>,
    rep_seq: &mut u64,
    risk: &mut RiskGuard,
    markout_queue: &mut VecDeque<MarkoutPending>,
    w_spread_sum: &mut f64,
    w_fill_den: &mut f64,
    mut fill_sink: Option<&mut VecDeque<FillNotice>>,
) {
    if !exchange_book.is_valid() {
        return;
    }
    let trade_px = trade.price_a_e8;
    let trade_qty = trade.qty_a_e8;
    let is_seller_agg = trade.is_buyer_maker();

    for o in active_orders.iter_mut() {
        if o.done || o.remaining_e8() <= 0 {
            o.done = true;
            continue;
        }
        let (strictly_through, at_level) = match o.side {
            Side::Buy if is_seller_agg => (trade_px < o.price_e8, trade_px == o.price_e8),
            Side::Sell if !is_seller_agg => (trade_px > o.price_e8, trade_px == o.price_e8),
            _ => (false, false),
        };
        if strictly_through {
            let rem = o.remaining_e8();
            o.filled_e8 += rem;
            o.done = true;
            record_fill(
                now_ms,
                o.client_order_id,
                o.side,
                o.price_e8,
                rem,
                true,
                o.cancel_pending,
                exchange_book,
                sim_cfg,
                initial_capital_usd,
                account,
                risk,
                markout_queue,
                w_spread_sum,
                w_fill_den,
                fill_sink.as_deref_mut(),
            );
            *rep_seq += 1;
            report_heap.push(ClientReport {
                rx_ms: now_ms + sim_cfg.feed_latency_ms,
                seq: *rep_seq,
                client_order_id: o.client_order_id,
                side: o.side,
                price_e8: o.price_e8,
                delta_filled_e8: rem,
                terminal: true,
            });
        } else if at_level {
            let fill_qty = if o.qty_ahead_e8 >= trade_qty {
                o.qty_ahead_e8 -= trade_qty;
                0
            } else {
                let excess = trade_qty - o.qty_ahead_e8;
                o.qty_ahead_e8 = 0;
                excess.min(o.remaining_e8())
            };
            if fill_qty > 0 {
                o.filled_e8 += fill_qty;
                let term = o.remaining_e8() == 0;
                if term {
                    o.done = true;
                }
                record_fill(
                    now_ms,
                    o.client_order_id,
                    o.side,
                    o.price_e8,
                    fill_qty,
                    true,
                    o.cancel_pending,
                    exchange_book,
                    sim_cfg,
                    initial_capital_usd,
                    account,
                    risk,
                    markout_queue,
                    w_spread_sum,
                    w_fill_den,
                    fill_sink.as_deref_mut(),
                );
                *rep_seq += 1;
                report_heap.push(ClientReport {
                    rx_ms: now_ms + sim_cfg.feed_latency_ms,
                    seq: *rep_seq,
                    client_order_id: o.client_order_id,
                    side: o.side,
                    price_e8: o.price_e8,
                    delta_filled_e8: fill_qty,
                    terminal: term,
                });
            }
        }
    }
    active_orders.retain(|o| !o.done);
}
