use serde::{Deserialize, Serialize};

use crate::features::FeatureEngine;
use crate::model::{ModelBundle, ModelPrediction, OnlineAdaptiveBias};
use crate::sim::{ClientCommand, ClientOrderView, HftStrategy, StrategyContext};
use crate::types::{
    round_lot_down, round_to_tick_down, round_to_tick_up, OrderKind, Side, StreamId, TickRecord,
    SCALE,
};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "strategy_kind")]
pub enum StrategyConfig {
    #[serde(rename = "naive_mm")]
    NaiveMm {
        order_notional_usd: f64,
        half_spread_bps: f64,
        gamma_bps: f64,
        max_pos_notional_usd: f64,
        reprice_ticks: i64,
        min_quote_life_ms: i64,
    },
    #[serde(rename = "ofi_taker")]
    OfiTaker {
        order_notional_usd: f64,
        ofi_threshold: f64,
        max_pos_notional_usd: f64,
        hold_ms: i64,
        cooldown_ms: i64,
    },
    #[serde(rename = "hawkes_hybrid")]
    HawkesHybrid(HawkesHybridConfig),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HawkesHybridConfig {
    pub order_notional_usd: f64,
    pub max_pos_notional_usd: f64,
    pub min_half_spread_bps: f64,
    pub spread_capture_mult: f64,
    pub vol_spread_mult: f64,
    pub gamma_bps: f64,
    pub toxic_cancel_bps: f64,
    pub hawkes_toxic_thresh: f64,
    pub toxic_widen_mult: f64,
    pub max_toxic_prob: f64,
    pub min_improve_spread_ticks: i64,
    pub reprice_deadband_ticks: i64,
    pub min_quote_life_ms: i64,
    pub decision_interval_ms: i64,
    pub enable_taker: bool,
    pub taker_edge_buffer_bps: f64,
    pub taker_fee_bps: f64,
    pub taker_cooldown_ms: i64,
    pub online_rls_lr: f64,
    pub max_feed_stale_ms: i64,
    pub fair_alpha_scale: f64,
    #[serde(default)]
    pub entry_alpha_bps: f64,
    #[serde(default)]
    pub meso_weight: f64,
    #[serde(default)]
    pub maker_fee_bps: f64,
    #[serde(default)]
    pub unwind_min_edge_bps: f64,
    #[serde(default)]
    pub unwind_stop_alpha_bps: f64,
    #[serde(default)]
    pub max_hold_ms: i64,
    #[serde(default)]
    pub entry_alpha_vol_mult: f64,
    #[serde(default = "default_neg_one")]
    pub qi_confirm_min: f64,
    #[serde(default)]
    pub passive_entry_cushion_bps: f64,
    // Parametric fallback weights when no ML ModelBundle is supplied
    pub w_basis: f64,
    pub w_leader_micro: f64,
    pub w_leader_ret: f64,
    pub w_hawkes: f64,
}

fn default_neg_one() -> f64 {
    -1.0
}

impl Default for HawkesHybridConfig {
    fn default() -> Self {
        Self {
            order_notional_usd: 1_500.0,
            max_pos_notional_usd: 6_000.0,
            min_half_spread_bps: 0.25,
            spread_capture_mult: 0.35,
            vol_spread_mult: 0.25,
            gamma_bps: 1.25,
            toxic_cancel_bps: 0.35,
            hawkes_toxic_thresh: 0.60,
            toxic_widen_mult: 2.2,
            max_toxic_prob: 0.72,
            min_improve_spread_ticks: 3,
            reprice_deadband_ticks: 1,
            min_quote_life_ms: 80,
            decision_interval_ms: 10,
            enable_taker: false,
            taker_edge_buffer_bps: 1.5,
            taker_fee_bps: 4.0,
            taker_cooldown_ms: 500,
            online_rls_lr: 0.0,
            max_feed_stale_ms: 2_000,
            fair_alpha_scale: 1.0,
            entry_alpha_bps: 0.35,
            meso_weight: 0.0,
            maker_fee_bps: 0.0,
            unwind_min_edge_bps: 0.0,
            unwind_stop_alpha_bps: 0.0,
            max_hold_ms: 0,
            entry_alpha_vol_mult: 0.0,
            qi_confirm_min: -1.0,
            passive_entry_cushion_bps: 0.0,
            w_basis: 0.55,
            w_leader_micro: 0.25,
            w_leader_ret: 0.25,
            w_hawkes: 0.20,
        }
    }
}

pub struct NaiveMmStrategy {
    order_notional_usd: f64,
    half_spread_bps: f64,
    gamma_bps: f64,
    max_pos_notional_usd: f64,
    reprice_ticks: i64,
    min_quote_life_ms: i64,
    last_decision_ms: i64,
}

impl NaiveMmStrategy {
    pub fn new(
        order_notional_usd: f64,
        half_spread_bps: f64,
        gamma_bps: f64,
        max_pos_notional_usd: f64,
        reprice_ticks: i64,
        min_quote_life_ms: i64,
    ) -> Self {
        Self {
            order_notional_usd,
            half_spread_bps,
            gamma_bps,
            max_pos_notional_usd,
            reprice_ticks,
            min_quote_life_ms,
            last_decision_ms: 0,
        }
    }
}

impl HftStrategy for NaiveMmStrategy {
    fn on_tick(
        &mut self,
        now_ms: i64,
        rec: &TickRecord,
        features: &FeatureEngine,
        ctx: &StrategyContext<'_>,
        out_cmds: &mut Vec<ClientCommand>,
    ) {
        if ctx.halted || rec.stream_id != StreamId::TargetQuote {
            return;
        }
        if now_ms - self.last_decision_ms < 25 {
            return;
        }
        let book = features.target_book();
        if !book.is_valid() {
            return;
        }
        self.last_decision_ms = now_ms;

        let mid = book.mid_f64();
        let qty_e8 = round_lot_down(
            ((self.order_notional_usd / mid) * (SCALE as f64)) as i64,
            ctx.lot_size_e8,
        );
        if qty_e8 <= 0 {
            return;
        }

        let pos_usd = (ctx.position_e8 as f64 / SCALE as f64) * mid;
        let q_norm = (pos_usd / self.max_pos_notional_usd).clamp(-1.5, 1.5);
        let skew_bps = q_norm * self.gamma_bps;

        let raw_bid = mid * (1.0 + (-skew_bps - self.half_spread_bps) * 1e-4);
        let raw_ask = mid * (1.0 + (-skew_bps + self.half_spread_bps) * 1e-4);

        let bid_e8 = round_to_tick_down((raw_bid * SCALE as f64).round() as i64, ctx.tick_size_e8)
            .min(book.ask_e8 - ctx.tick_size_e8);
        let ask_e8 = round_to_tick_up((raw_ask * SCALE as f64).round() as i64, ctx.tick_size_e8)
            .max(book.bid_e8 + ctx.tick_size_e8);

        let want_buy = pos_usd < self.max_pos_notional_usd * 0.95;
        let want_sell = pos_usd > -self.max_pos_notional_usd * 0.95;

        reconcile_side(
            now_ms,
            Side::Buy,
            want_buy,
            bid_e8,
            qty_e8,
            ctx.tick_size_e8,
            self.reprice_ticks,
            self.min_quote_life_ms,
            false,
            ctx.client_open_orders,
            out_cmds,
        );
        reconcile_side(
            now_ms,
            Side::Sell,
            want_sell,
            ask_e8,
            qty_e8,
            ctx.tick_size_e8,
            self.reprice_ticks,
            self.min_quote_life_ms,
            false,
            ctx.client_open_orders,
            out_cmds,
        );
    }
}

pub struct OfiTakerStrategy {
    order_notional_usd: f64,
    ofi_threshold: f64,
    max_pos_notional_usd: f64,
    hold_ms: i64,
    cooldown_ms: i64,
    entry_ts_ms: i64,
    last_action_ms: i64,
}

impl OfiTakerStrategy {
    pub fn new(
        order_notional_usd: f64,
        ofi_threshold: f64,
        max_pos_notional_usd: f64,
        hold_ms: i64,
        cooldown_ms: i64,
    ) -> Self {
        Self {
            order_notional_usd,
            ofi_threshold,
            max_pos_notional_usd,
            hold_ms,
            cooldown_ms,
            entry_ts_ms: 0,
            last_action_ms: 0,
        }
    }
}

impl HftStrategy for OfiTakerStrategy {
    fn on_tick(
        &mut self,
        now_ms: i64,
        _rec: &TickRecord,
        features: &FeatureEngine,
        ctx: &StrategyContext<'_>,
        out_cmds: &mut Vec<ClientCommand>,
    ) {
        if ctx.halted || !features.is_ready(now_ms, 2_000) {
            return;
        }
        let book = features.target_book();
        let mid = book.mid_f64();
        if ctx.position_e8 != 0 {
            if ctx.client_open_orders.is_empty()
                && now_ms - self.entry_ts_ms >= self.hold_ms
                && now_ms - self.last_action_ms >= 50
            {
                let side = if ctx.position_e8 > 0 {
                    Side::Sell
                } else {
                    Side::Buy
                };
                let px = if side == Side::Sell {
                    book.bid_e8
                } else {
                    book.ask_e8
                };
                out_cmds.push(ClientCommand::Submit {
                    client_order_id: 0,
                    side,
                    kind: OrderKind::IocTaker,
                    price_e8: px,
                    qty_e8: ctx.position_e8.abs(),
                });
                self.last_action_ms = now_ms;
            }
            return;
        }
        if now_ms - self.last_action_ms < self.cooldown_ms {
            return;
        }
        let f = features.extract(now_ms);
        let ofi_sig = f[7] + 0.5 * f[5]; // target_ofi_100ms + 0.5*leader_ofi_100ms
        if ofi_sig.abs() < self.ofi_threshold {
            return;
        }
        let qty_e8 = round_lot_down(
            ((self.order_notional_usd.min(self.max_pos_notional_usd) / mid) * (SCALE as f64))
                as i64,
            ctx.lot_size_e8,
        );
        if qty_e8 <= 0 {
            return;
        }
        let (side, px) = if ofi_sig > 0.0 {
            (Side::Buy, book.ask_e8)
        } else {
            (Side::Sell, book.bid_e8)
        };
        out_cmds.push(ClientCommand::Submit {
            client_order_id: 0,
            side,
            kind: OrderKind::IocTaker,
            price_e8: px,
            qty_e8,
        });
        self.entry_ts_ms = now_ms;
        self.last_action_ms = now_ms;
    }
}

pub struct HawkesHybridStrategy {
    pub cfg: HawkesHybridConfig,
    pub model: Option<ModelBundle>,
    pub online_bias: OnlineAdaptiveBias,
    last_decision_ms: i64,
    last_taker_ms: i64,
}

impl HawkesHybridStrategy {
    pub fn new(cfg: HawkesHybridConfig, model: Option<ModelBundle>) -> Self {
        let lr = cfg.online_rls_lr;
        Self {
            cfg,
            model,
            online_bias: OnlineAdaptiveBias::new(lr),
            last_decision_ms: 0,
            last_taker_ms: 0,
        }
    }
}

impl HftStrategy for HawkesHybridStrategy {
    fn on_tick(
        &mut self,
        now_ms: i64,
        _rec: &TickRecord,
        features: &FeatureEngine,
        ctx: &StrategyContext<'_>,
        out_cmds: &mut Vec<ClientCommand>,
    ) {
        if ctx.halted {
            if !ctx.client_open_orders.is_empty() {
                out_cmds.push(ClientCommand::CancelAll);
            }
            return;
        }

        if !features.is_ready(now_ms, self.cfg.max_feed_stale_ms) {
            if !ctx.client_open_orders.is_empty() {
                out_cmds.push(ClientCommand::CancelAll);
            }
            return;
        }

        let book = features.target_book();
        let mid = book.mid_f64();
        let f = features.extract(now_ms);

        let pred = match &self.model {
            Some(m) => m.infer_all(&f),
            None => {
                // Deterministic structural cross-asset lead-lag + Hawkes impulse
                let fair = self.cfg.w_basis * f[0]
                    + self.cfg.w_leader_micro * f[1]
                    + self.cfg.w_leader_ret * (f[9] + 0.4 * f[10])
                    + self.cfg.w_hawkes * f[14];
                ModelPrediction {
                    fair_1s_bps: fair,
                    fair_meso_bps: fair,
                    tox_prob: 0.0,
                    tox_down_prob: 0.0,
                    tox_up_prob: 0.0,
                }
            }
        };
        let w_m = self.cfg.meso_weight.clamp(0.0, 1.0);
        let raw_fair_bps = (1.0 - w_m) * pred.fair_1s_bps + w_m * pred.fair_meso_bps;
        let tox_down = pred.tox_down_prob;
        let tox_up = pred.tox_up_prob;

        let horizon_ms = self.model.as_ref().map(|m| m.horizon_ms).unwrap_or(1_000);
        self.online_bias
            .observe_and_record(now_ms, mid, raw_fair_bps, horizon_ms);

        let entry_signal_bps = raw_fair_bps * self.cfg.fair_alpha_scale;
        let alpha_bps = (raw_fair_bps + self.online_bias.bias_bps) * self.cfg.fair_alpha_scale;
        let hawkes_imb = f[14];

        // Immediate emergency toxicity shield: pull exposed side IMMEDIATELY using bidirectional toxicity!
        let bid_emergency_pull = entry_signal_bps < -self.cfg.toxic_cancel_bps
            || hawkes_imb < -self.cfg.hawkes_toxic_thresh
            || tox_down > self.cfg.max_toxic_prob;
        let ask_emergency_pull = entry_signal_bps > self.cfg.toxic_cancel_bps
            || hawkes_imb > self.cfg.hawkes_toxic_thresh
            || tox_up > self.cfg.max_toxic_prob;

        if bid_emergency_pull || ask_emergency_pull {
            for o in ctx.client_open_orders {
                if !o.cancel_sent
                    && ((o.side == Side::Buy && bid_emergency_pull)
                        || (o.side == Side::Sell && ask_emergency_pull))
                {
                    out_cmds.push(ClientCommand::Cancel {
                        client_order_id: o.client_order_id,
                    });
                }
            }
        }

        if now_ms - self.last_decision_ms < self.cfg.decision_interval_ms {
            return;
        }
        self.last_decision_ms = now_ms;

        let qty_e8 = round_lot_down(
            ((self.cfg.order_notional_usd / mid) * (SCALE as f64)) as i64,
            ctx.lot_size_e8,
        );
        if qty_e8 <= 0 {
            return;
        }

        let pos_usd = (ctx.position_e8 as f64 / SCALE as f64) * mid;
        let q_norm = (pos_usd / self.cfg.max_pos_notional_usd).clamp(-1.5, 1.5);

        // Opportunistic Cross-Pair Taker Sweep when multi-horizon edge clears taker fees + spread
        if self.cfg.enable_taker && now_ms - self.last_taker_ms >= self.cfg.taker_cooldown_ms {
            let spread_bps = book.spread_bps();
            let req_edge = self.cfg.taker_fee_bps + 0.5 * spread_bps + self.cfg.taker_edge_buffer_bps;
            let taker_sig = if pred.fair_meso_bps.abs() > alpha_bps.abs()
                && pred.fair_meso_bps.signum() == alpha_bps.signum()
            {
                pred.fair_meso_bps * self.cfg.fair_alpha_scale
            } else {
                alpha_bps
            };
            if taker_sig > req_edge && tox_up <= self.cfg.max_toxic_prob && pos_usd < self.cfg.max_pos_notional_usd * 0.8 {
                out_cmds.push(ClientCommand::Submit {
                    client_order_id: 0,
                    side: Side::Buy,
                    kind: OrderKind::IocTaker,
                    price_e8: book.ask_e8,
                    qty_e8,
                });
                self.last_taker_ms = now_ms;
            } else if taker_sig < -req_edge && tox_down <= self.cfg.max_toxic_prob && pos_usd > -self.cfg.max_pos_notional_usd * 0.8 {
                out_cmds.push(ClientCommand::Submit {
                    client_order_id: 0,
                    side: Side::Sell,
                    kind: OrderKind::IocTaker,
                    price_e8: book.bid_e8,
                    qty_e8,
                });
                self.last_taker_ms = now_ms;
            }
        }

        // Dynamic Avellaneda-Stoikov reservation + fee floor + bidirectional adverse-selection widening
        let vol_bps = features.ewma_vol_bps();
        let spread_bps = book.spread_bps();
        let fee_half = if self.cfg.maker_fee_bps > 0.0 {
            self.cfg.maker_fee_bps + 0.15
        } else {
            0.0
        };
        let base_half = self
            .cfg
            .min_half_spread_bps
            .max(fee_half)
            .max(self.cfg.spread_capture_mult * spread_bps + self.cfg.vol_spread_mult * vol_bps);

        let inv_skew_bps = q_norm * self.cfg.gamma_bps;
        let tox_floor = 0.5 * self.cfg.max_toxic_prob;
        let bid_tox_pen = if tox_down > tox_floor {
            self.cfg.passive_entry_cushion_bps + (tox_down - tox_floor) * 12.0
        } else {
            0.0
        };
        let ask_tox_pen = if tox_up > tox_floor {
            self.cfg.passive_entry_cushion_bps + (tox_up - tox_floor) * 12.0
        } else {
            0.0
        };

        // Widen exposed side sharply against unfavorable directional pressure
        let bid_offset = base_half
            + bid_tox_pen
            + (-alpha_bps).max(0.0) * self.cfg.toxic_widen_mult
            + (-hawkes_imb).max(0.0) * 0.5;
        let ask_offset = base_half
            + ask_tox_pen
            + alpha_bps.max(0.0) * self.cfg.toxic_widen_mult
            + hawkes_imb.max(0.0) * 0.5;

        let reservation_shift_bps = alpha_bps - inv_skew_bps;
        let raw_bid = mid * (1.0 + (reservation_shift_bps - bid_offset) * 1e-4);
        let raw_ask = mid * (1.0 + (reservation_shift_bps + ask_offset) * 1e-4);

        let spread_ticks = (book.ask_e8 - book.bid_e8) / ctx.tick_size_e8.max(1);
        let mut bid_e8 = round_to_tick_down((raw_bid * SCALE as f64).round() as i64, ctx.tick_size_e8);
        let mut ask_e8 = round_to_tick_up((raw_ask * SCALE as f64).round() as i64, ctx.tick_size_e8);

        let has_short_to_unwind = pos_usd < -self.cfg.order_notional_usd * 0.25;
        let has_long_to_unwind = pos_usd > self.cfg.order_notional_usd * 0.25;

        // Allow 1-tick spread improvement when spread is wide & side is safe (or urgently unwinding inventory)
        if spread_ticks >= self.cfg.min_improve_spread_ticks || (spread_ticks >= 2 && (has_short_to_unwind || has_long_to_unwind)) {
            if !bid_emergency_pull && (has_short_to_unwind || q_norm < 0.3) && bid_e8 > book.bid_e8 {
                bid_e8 = bid_e8.min(book.bid_e8 + ctx.tick_size_e8);
            }
            if !ask_emergency_pull && (has_long_to_unwind || q_norm > -0.3) && ask_e8 < book.ask_e8 {
                ask_e8 = ask_e8.max(book.ask_e8 - ctx.tick_size_e8);
            }
        }

        // Entry-cost profit floor on unwind: never sell longs / cover shorts below entry+fees
        // unless inventory approaches limits, max hold expires, or signal sharply reverses.
        if ctx.avg_entry_price_e8 > 0
            && (self.cfg.unwind_min_edge_bps > 0.0 || self.cfg.maker_fee_bps > 0.0)
        {
            let target_edge = (2.0 * self.cfg.maker_fee_bps + self.cfg.unwind_min_edge_bps) * 1e-4;
            let hold_expired = self.cfg.max_hold_ms > 0 && ctx.pos_age_ms >= self.cfg.max_hold_ms;
            if has_long_to_unwind {
                let stop_flipped = self.cfg.unwind_stop_alpha_bps > 0.0
                    && entry_signal_bps <= -self.cfg.unwind_stop_alpha_bps;
                if q_norm < 0.85 && !stop_flipped && !hold_expired {
                    let min_ask = round_to_tick_up(
                        ((ctx.avg_entry_price_e8 as f64) * (1.0 + target_edge)).round() as i64,
                        ctx.tick_size_e8,
                    );
                    ask_e8 = ask_e8.max(min_ask);
                }
            } else if has_short_to_unwind {
                let stop_flipped = self.cfg.unwind_stop_alpha_bps > 0.0
                    && entry_signal_bps >= self.cfg.unwind_stop_alpha_bps;
                if q_norm > -0.85 && !stop_flipped && !hold_expired {
                    let max_bid = round_to_tick_down(
                        ((ctx.avg_entry_price_e8 as f64) * (1.0 - target_edge)).round() as i64,
                        ctx.tick_size_e8,
                    );
                    bid_e8 = bid_e8.min(max_bid);
                }
            }
        }

        // Strict Post-Only guard: never cross opposite BBO
        bid_e8 = bid_e8.min(book.ask_e8 - ctx.tick_size_e8);
        ask_e8 = ask_e8.max(book.bid_e8 + ctx.tick_size_e8);

        // Directional conviction gate uses volatility-adaptive unbiased forecast + L1 imbalance confirm
        let eff_entry_alpha = self
            .cfg
            .entry_alpha_bps
            .max(self.cfg.entry_alpha_vol_mult * vol_bps);
        let t_qi = f[4];
        let want_open_buy = entry_signal_bps >= eff_entry_alpha
            && !bid_emergency_pull
            && tox_down <= self.cfg.max_toxic_prob
            && t_qi >= self.cfg.qi_confirm_min
            && pos_usd < self.cfg.max_pos_notional_usd * 0.92;
        let want_open_sell = entry_signal_bps <= -eff_entry_alpha
            && !ask_emergency_pull
            && tox_up <= self.cfg.max_toxic_prob
            && t_qi <= -self.cfg.qi_confirm_min
            && pos_usd > -self.cfg.max_pos_notional_usd * 0.92;

        let allow_buy = want_open_buy
            || (has_short_to_unwind && (!bid_emergency_pull || pos_usd < -self.cfg.max_pos_notional_usd * 0.75));
        let allow_sell = want_open_sell
            || (has_long_to_unwind && (!ask_emergency_pull || pos_usd > self.cfg.max_pos_notional_usd * 0.75));

        reconcile_side(
            now_ms,
            Side::Buy,
            allow_buy,
            bid_e8,
            qty_e8,
            ctx.tick_size_e8,
            self.cfg.reprice_deadband_ticks,
            self.cfg.min_quote_life_ms,
            bid_emergency_pull,
            ctx.client_open_orders,
            out_cmds,
        );
        reconcile_side(
            now_ms,
            Side::Sell,
            allow_sell,
            ask_e8,
            qty_e8,
            ctx.tick_size_e8,
            self.cfg.reprice_deadband_ticks,
            self.cfg.min_quote_life_ms,
            ask_emergency_pull,
            ctx.client_open_orders,
            out_cmds,
        );
    }
}

#[allow(clippy::too_many_arguments)]
fn reconcile_side(
    now_ms: i64,
    side: Side,
    want_quote: bool,
    target_price_e8: i64,
    qty_e8: i64,
    tick_size_e8: i64,
    deadband_ticks: i64,
    min_quote_life_ms: i64,
    force_cancel: bool,
    open_orders: &[ClientOrderView],
    out_cmds: &mut Vec<ClientCommand>,
) {
    let existing = open_orders.iter().find(|o| o.side == side && !o.cancel_sent);
    if !want_quote || target_price_e8 <= 0 {
        if let Some(o) = existing {
            if force_cancel || (now_ms - o.created_ms >= min_quote_life_ms / 2) {
                out_cmds.push(ClientCommand::Cancel {
                    client_order_id: o.client_order_id,
                });
            }
        }
        return;
    }

    match existing {
        Some(o) => {
            let diff_ticks = (o.price_e8 - target_price_e8).abs() / tick_size_e8.max(1);
            let age = now_ms - o.created_ms;
            // Instant risk-backoff: never hold an over-aggressive quote for min_quote_life_ms!
            let backing_off = match side {
                Side::Buy => target_price_e8 < o.price_e8,
                Side::Sell => target_price_e8 > o.price_e8,
            };
            if force_cancel || (backing_off && diff_ticks >= 1) || (diff_ticks > deadband_ticks && age >= min_quote_life_ms) {
                out_cmds.push(ClientCommand::Cancel {
                    client_order_id: o.client_order_id,
                });
            }
        }
        None => {
            // Only submit if no pending cancel on this side is still inflating open order count
            let any_pending_on_side = open_orders.iter().any(|o| o.side == side);
            if !any_pending_on_side {
                out_cmds.push(ClientCommand::Submit {
                    client_order_id: 0,
                    side,
                    kind: OrderKind::PostOnlyLimit,
                    price_e8: target_price_e8,
                    qty_e8,
                });
            }
        }
    }
}

pub enum AnyStrategy {
    NaiveMm(NaiveMmStrategy),
    OfiTaker(OfiTakerStrategy),
    HawkesHybrid(HawkesHybridStrategy),
}

impl AnyStrategy {
    pub fn from_config(cfg: StrategyConfig, model: Option<ModelBundle>) -> Self {
        match cfg {
            StrategyConfig::NaiveMm {
                order_notional_usd,
                half_spread_bps,
                gamma_bps,
                max_pos_notional_usd,
                reprice_ticks,
                min_quote_life_ms,
            } => Self::NaiveMm(NaiveMmStrategy::new(
                order_notional_usd,
                half_spread_bps,
                gamma_bps,
                max_pos_notional_usd,
                reprice_ticks,
                min_quote_life_ms,
            )),
            StrategyConfig::OfiTaker {
                order_notional_usd,
                ofi_threshold,
                max_pos_notional_usd,
                hold_ms,
                cooldown_ms,
            } => Self::OfiTaker(OfiTakerStrategy::new(
                order_notional_usd,
                ofi_threshold,
                max_pos_notional_usd,
                hold_ms,
                cooldown_ms,
            )),
            StrategyConfig::HawkesHybrid(hcfg) => {
                Self::HawkesHybrid(HawkesHybridStrategy::new(hcfg, model))
            }
        }
    }
}

impl HftStrategy for AnyStrategy {
    fn on_tick(
        &mut self,
        now_ms: i64,
        rec: &TickRecord,
        features: &FeatureEngine,
        ctx: &StrategyContext<'_>,
        out_cmds: &mut Vec<ClientCommand>,
    ) {
        match self {
            Self::NaiveMm(s) => s.on_tick(now_ms, rec, features, ctx, out_cmds),
            Self::OfiTaker(s) => s.on_tick(now_ms, rec, features, ctx, out_cmds),
            Self::HawkesHybrid(s) => s.on_tick(now_ms, rec, features, ctx, out_cmds),
        }
    }
}
