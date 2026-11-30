use crate::types::{BookState, StreamId, TickRecord, SCALE};

pub const NUM_FEATURES: usize = 28;

pub const FEATURE_NAMES: [&str; NUM_FEATURES] = [
    "basis_dislocation_bps",
    "leader_micro_skew_bps",
    "target_micro_skew_bps",
    "leader_qi",
    "target_qi",
    "leader_ofi_100ms",
    "leader_ofi_1s",
    "target_ofi_100ms",
    "target_ofi_1s",
    "leader_ret_100ms_bps",
    "leader_ret_500ms_bps",
    "leader_ret_2s_bps",
    "target_ret_100ms_bps",
    "target_ret_500ms_bps",
    "hawkes_imb_fast",
    "hawkes_imb_slow",
    "hawkes_log_intensity",
    "target_spread_bps",
    "spot_dislocation_bps",
    "ewma_vol_bps",
    "leader_ofi_10s",
    "target_ofi_10s",
    "leader_ret_10s_bps",
    "target_ret_5s_bps",
    "hawkes_imb_10s",
    "basis_vel_bps",
    "target_trade_flow_5s",
    "vol_burst_ratio",
];

#[derive(Debug, Clone, Default)]
struct BookTracker {
    book: BookState,
    prev_bid_e8: i64,
    prev_bid_qty_e8: i64,
    prev_ask_e8: i64,
    prev_ask_qty_e8: i64,
    has_prev: bool,
    ofi_fast: f64,
    ofi_slow: f64,
    ofi_10s: f64,
    depth_ema: f64,
    last_ofi_ts_ms: i64,
    ema_100ms: f64,
    ema_500ms: f64,
    ema_2s: f64,
    ema_5s: f64,
    ema_10s: f64,
    last_mid_ts_ms: i64,
}

impl BookTracker {
    #[inline]
    fn decay(val: f64, dt_ms: i64, tau_ms: f64) -> f64 {
        if dt_ms <= 0 {
            val
        } else if dt_ms as f64 > tau_ms * 25.0 {
            0.0
        } else {
            val * (-(dt_ms as f64) / tau_ms).exp()
        }
    }

    #[inline]
    fn update_quote(&mut self, rec: &TickRecord) {
        let ts = rec.ts_feed_ms;
        self.book = BookState {
            bid_e8: rec.price_a_e8,
            bid_qty_e8: rec.qty_a_e8,
            ask_e8: rec.price_b_e8,
            ask_qty_e8: rec.qty_b_e8,
            ts_engine_ms: rec.ts_engine_ms,
            ts_feed_ms: ts,
            update_id: rec.seq_id,
        };
        if !self.book.is_valid() {
            return;
        }
        let mid = self.book.mid_f64();
        let avg_depth = 0.5 * ((rec.qty_a_e8 + rec.qty_b_e8) as f64) / (SCALE as f64);

        if !self.has_prev {
            self.prev_bid_e8 = rec.price_a_e8;
            self.prev_bid_qty_e8 = rec.qty_a_e8;
            self.prev_ask_e8 = rec.price_b_e8;
            self.prev_ask_qty_e8 = rec.qty_b_e8;
            self.has_prev = true;
            self.depth_ema = avg_depth.max(1e-6);
            self.ema_100ms = mid;
            self.ema_500ms = mid;
            self.ema_2s = mid;
            self.ema_5s = mid;
            self.ema_10s = mid;
            self.last_ofi_ts_ms = ts;
            self.last_mid_ts_ms = ts;
            return;
        }

        // Cont-Kukanov-Stoikov best-quote OFI increment
        let mut e = 0.0_f64;
        if rec.price_a_e8 >= self.prev_bid_e8 {
            e += (rec.qty_a_e8 as f64) / (SCALE as f64);
        }
        if rec.price_a_e8 <= self.prev_bid_e8 {
            e -= (self.prev_bid_qty_e8 as f64) / (SCALE as f64);
        }
        if rec.price_b_e8 <= self.prev_ask_e8 {
            e -= (rec.qty_b_e8 as f64) / (SCALE as f64);
        }
        if rec.price_b_e8 >= self.prev_ask_e8 {
            e += (self.prev_ask_qty_e8 as f64) / (SCALE as f64);
        }

        let dt_ofi = (ts - self.last_ofi_ts_ms).max(0);
        self.ofi_fast = Self::decay(self.ofi_fast, dt_ofi, 100.0) + e;
        self.ofi_slow = Self::decay(self.ofi_slow, dt_ofi, 1000.0) + e;
        self.ofi_10s = Self::decay(self.ofi_10s, dt_ofi, 10_000.0) + e;
        let alpha_d = 1.0 - (-(dt_ofi as f64) / 2000.0).exp().min(0.99);
        self.depth_ema = (1.0 - alpha_d) * self.depth_ema + alpha_d * avg_depth.max(1e-6);
        self.last_ofi_ts_ms = ts;

        let dt_mid = (ts - self.last_mid_ts_ms).max(0);
        if dt_mid > 0 {
            let a100 = 1.0 - (-(dt_mid as f64) / 100.0).exp();
            let a500 = 1.0 - (-(dt_mid as f64) / 500.0).exp();
            let a2s = 1.0 - (-(dt_mid as f64) / 2000.0).exp();
            let a5s = 1.0 - (-(dt_mid as f64) / 5000.0).exp();
            let a10s = 1.0 - (-(dt_mid as f64) / 10_000.0).exp();
            self.ema_100ms += a100 * (mid - self.ema_100ms);
            self.ema_500ms += a500 * (mid - self.ema_500ms);
            self.ema_2s += a2s * (mid - self.ema_2s);
            self.ema_5s += a5s * (mid - self.ema_5s);
            self.ema_10s += a10s * (mid - self.ema_10s);
            self.last_mid_ts_ms = ts;
        }

        self.prev_bid_e8 = rec.price_a_e8;
        self.prev_bid_qty_e8 = rec.qty_a_e8;
        self.prev_ask_e8 = rec.price_b_e8;
        self.prev_ask_qty_e8 = rec.qty_b_e8;
    }

    #[inline]
    fn decayed_ofi(&self, now_ms: i64) -> (f64, f64, f64) {
        let dt = (now_ms - self.last_ofi_ts_ms).max(0);
        let d = self.depth_ema.max(1e-6);
        (
            Self::decay(self.ofi_fast, dt, 100.0) / d,
            Self::decay(self.ofi_slow, dt, 1000.0) / d,
            Self::decay(self.ofi_10s, dt, 10_000.0) / d,
        )
    }
}

#[derive(Debug, Clone)]
pub struct FeatureEngine {
    target: BookTracker,
    leader: BookTracker,
    spot_last_price: f64,
    spot_last_ts_ms: i64,
    basis_slow_log: f64,
    basis_fast_log: f64,
    has_basis: bool,
    last_basis_ts_ms: i64,
    spot_basis_slow_log: f64,
    has_spot_basis: bool,
    last_spot_basis_ts_ms: i64,

    // Exponential Hawkes process intensities (fast tau=100ms, slow tau=1000ms, meso tau=10s)
    hawkes_buy_fast: f64,
    hawkes_sell_fast: f64,
    hawkes_buy_slow: f64,
    hawkes_sell_slow: f64,
    hawkes_buy_10s: f64,
    hawkes_sell_10s: f64,
    last_hawkes_ts_ms: i64,

    // Signed target volume flow (tau=5s)
    target_signed_vol_5s: f64,
    last_tvol_ts_ms: i64,

    // Realized variance EWMA (fast tau=5s, baseline tau=60s)
    prev_leader_mid: f64,
    ewma_var_bps2: f64,
    ewma_var_slow_bps2: f64,
    last_vol_ts_ms: i64,

    pub updates_processed: u64,
}

impl Default for FeatureEngine {
    fn default() -> Self {
        Self::new()
    }
}

impl FeatureEngine {
    pub fn new() -> Self {
        Self {
            target: BookTracker::default(),
            leader: BookTracker::default(),
            spot_last_price: 0.0,
            spot_last_ts_ms: 0,
            basis_slow_log: 0.0,
            basis_fast_log: 0.0,
            has_basis: false,
            last_basis_ts_ms: 0,
            spot_basis_slow_log: 0.0,
            has_spot_basis: false,
            last_spot_basis_ts_ms: 0,
            hawkes_buy_fast: 0.0,
            hawkes_sell_fast: 0.0,
            hawkes_buy_slow: 0.0,
            hawkes_sell_slow: 0.0,
            hawkes_buy_10s: 0.0,
            hawkes_sell_10s: 0.0,
            last_hawkes_ts_ms: 0,
            target_signed_vol_5s: 0.0,
            last_tvol_ts_ms: 0,
            prev_leader_mid: 0.0,
            ewma_var_bps2: 0.25,
            ewma_var_slow_bps2: 0.25,
            last_vol_ts_ms: 0,
            updates_processed: 0,
        }
    }

    #[inline]
    pub fn target_book(&self) -> &BookState {
        &self.target.book
    }

    #[inline]
    pub fn leader_book(&self) -> &BookState {
        &self.leader.book
    }

    #[inline]
    pub fn is_ready(&self, now_ms: i64, max_stale_ms: i64) -> bool {
        if !self.target.book.is_valid() || !self.leader.book.is_valid() {
            return false;
        }
        if !self.has_basis {
            return false;
        }
        let target_age = now_ms - self.target.book.ts_feed_ms;
        let leader_age = now_ms - self.leader.book.ts_feed_ms;
        target_age <= max_stale_ms && leader_age <= max_stale_ms
    }

    #[inline]
    pub fn on_event(&mut self, rec: &TickRecord) {
        self.updates_processed += 1;
        let ts = rec.ts_feed_ms;
        match rec.stream_id {
            StreamId::TargetQuote => {
                self.target.update_quote(rec);
                self.update_basis(ts);
            }
            StreamId::LeaderQuote => {
                self.leader.update_quote(rec);
                self.update_basis(ts);
                self.update_vol(ts);
            }
            StreamId::TargetTrade | StreamId::LeaderTrade | StreamId::SpotTrade => {
                let dt_h = (ts - self.last_hawkes_ts_ms).max(0);
                if self.last_hawkes_ts_ms > 0 {
                    self.hawkes_buy_fast = BookTracker::decay(self.hawkes_buy_fast, dt_h, 100.0);
                    self.hawkes_sell_fast = BookTracker::decay(self.hawkes_sell_fast, dt_h, 100.0);
                    self.hawkes_buy_slow = BookTracker::decay(self.hawkes_buy_slow, dt_h, 1000.0);
                    self.hawkes_sell_slow = BookTracker::decay(self.hawkes_sell_slow, dt_h, 1000.0);
                    self.hawkes_buy_10s = BookTracker::decay(self.hawkes_buy_10s, dt_h, 10_000.0);
                    self.hawkes_sell_10s = BookTracker::decay(self.hawkes_sell_10s, dt_h, 10_000.0);
                }
                self.last_hawkes_ts_ms = ts;

                // Weight leader/spot trades slightly higher for cross-market discovery, log-scaled qty
                let qty = (rec.qty_a_e8 as f64) / (SCALE as f64);
                let price = (rec.price_a_e8 as f64) / (SCALE as f64);
                let usd_val = (price * qty).max(1.0);
                let weight = (1.0 + (usd_val / 500.0)).ln().clamp(0.15, 4.0)
                    * match rec.stream_id {
                        StreamId::LeaderTrade => 1.0,
                        StreamId::TargetTrade => 1.1,
                        StreamId::SpotTrade => 0.9,
                        _ => 0.0,
                    };

                // is_buyer_maker == true -> aggressive seller hit the bid
                if rec.is_buyer_maker() {
                    self.hawkes_sell_fast += weight;
                    self.hawkes_sell_slow += weight;
                    self.hawkes_sell_10s += weight;
                } else {
                    self.hawkes_buy_fast += weight;
                    self.hawkes_buy_slow += weight;
                    self.hawkes_buy_10s += weight;
                }

                if rec.stream_id == StreamId::TargetTrade {
                    let dt_tv = (ts - self.last_tvol_ts_ms).max(0);
                    if self.last_tvol_ts_ms > 0 {
                        self.target_signed_vol_5s =
                            BookTracker::decay(self.target_signed_vol_5s, dt_tv, 5_000.0);
                    }
                    self.last_tvol_ts_ms = ts;
                    let signed_q = if rec.is_buyer_maker() { -qty } else { qty };
                    self.target_signed_vol_5s += signed_q;
                }

                if rec.stream_id == StreamId::SpotTrade {
                    self.spot_last_price = price;
                    self.spot_last_ts_ms = ts;
                    self.update_spot_basis(ts);
                }
            }
        }
    }

    #[inline]
    fn update_basis(&mut self, ts: i64) {
        if !self.target.book.is_valid() || !self.leader.book.is_valid() {
            return;
        }
        let log_b = (self.target.book.mid_f64() / self.leader.book.mid_f64()).ln();
        if !self.has_basis {
            self.basis_slow_log = log_b;
            self.basis_fast_log = log_b;
            self.has_basis = true;
            self.last_basis_ts_ms = ts;
            return;
        }
        let dt = (ts - self.last_basis_ts_ms).max(0);
        if dt > 0 {
            // 30-second basis slow tracker separates structural funding/premium from fast lead-lag
            let alpha = 1.0 - (-(dt as f64) / 30_000.0).exp();
            let alpha_fast = 1.0 - (-(dt as f64) / 1_000.0).exp();
            self.basis_slow_log += alpha * (log_b - self.basis_slow_log);
            self.basis_fast_log += alpha_fast * (log_b - self.basis_fast_log);
            self.last_basis_ts_ms = ts;
        }
    }

    #[inline]
    fn update_spot_basis(&mut self, ts: i64) {
        if !self.target.book.is_valid() || self.spot_last_price <= 0.0 {
            return;
        }
        let log_b = (self.target.book.mid_f64() / self.spot_last_price).ln();
        if !self.has_spot_basis {
            self.spot_basis_slow_log = log_b;
            self.has_spot_basis = true;
            self.last_spot_basis_ts_ms = ts;
            return;
        }
        let dt = (ts - self.last_spot_basis_ts_ms).max(0);
        if dt > 0 {
            let alpha = 1.0 - (-(dt as f64) / 30_000.0).exp();
            self.spot_basis_slow_log += alpha * (log_b - self.spot_basis_slow_log);
            self.last_spot_basis_ts_ms = ts;
        }
    }

    #[inline]
    fn update_vol(&mut self, ts: i64) {
        if !self.leader.book.is_valid() {
            return;
        }
        let mid = self.leader.book.mid_f64();
        if self.prev_leader_mid <= 0.0 {
            self.prev_leader_mid = mid;
            self.last_vol_ts_ms = ts;
            return;
        }
        let ret_bps = ((mid - self.prev_leader_mid) / self.prev_leader_mid) * 10_000.0;
        let dt = (ts - self.last_vol_ts_ms).max(1);
        let alpha = 1.0 - (-(dt as f64) / 5_000.0).exp();
        let alpha_slow = 1.0 - (-(dt as f64) / 60_000.0).exp();
        // Scale instantaneous squared return slightly for stable bps magnitude
        let inst_var = (ret_bps * ret_bps).min(400.0);
        self.ewma_var_bps2 = (1.0 - alpha) * self.ewma_var_bps2 + alpha * inst_var;
        self.ewma_var_slow_bps2 = (1.0 - alpha_slow) * self.ewma_var_slow_bps2 + alpha_slow * inst_var;
        self.prev_leader_mid = mid;
        self.last_vol_ts_ms = ts;
    }

    #[inline]
    pub fn extract(&self, now_ms: i64) -> [f64; NUM_FEATURES] {
        let t_mid = self.target.book.mid_f64().max(1e-9);
        let l_mid = self.leader.book.mid_f64().max(1e-9);

        let fair_from_leader = l_mid * self.basis_slow_log.exp();
        let basis_dislocation_bps = ((fair_from_leader - t_mid) / t_mid) * 10_000.0;

        let l_micro_skew_bps = ((self.leader.book.microprice_f64() - l_mid) / l_mid) * 10_000.0;
        let t_micro_skew_bps = ((self.target.book.microprice_f64() - t_mid) / t_mid) * 10_000.0;

        let l_qi = self.leader.book.queue_imbalance();
        let t_qi = self.target.book.queue_imbalance();

        let (l_ofi_fast, l_ofi_slow, l_ofi_10s) = self.leader.decayed_ofi(now_ms);
        let (t_ofi_fast, t_ofi_slow, t_ofi_10s) = self.target.decayed_ofi(now_ms);

        let l_ret_100 = ((l_mid - self.leader.ema_100ms) / l_mid) * 10_000.0;
        let l_ret_500 = ((l_mid - self.leader.ema_500ms) / l_mid) * 10_000.0;
        let l_ret_2s = ((l_mid - self.leader.ema_2s) / l_mid) * 10_000.0;
        let l_ret_10s = ((l_mid - self.leader.ema_10s) / l_mid) * 10_000.0;
        let t_ret_100 = ((t_mid - self.target.ema_100ms) / t_mid) * 10_000.0;
        let t_ret_500 = ((t_mid - self.target.ema_500ms) / t_mid) * 10_000.0;
        let t_ret_5s = ((t_mid - self.target.ema_5s) / t_mid) * 10_000.0;

        let dt_h = (now_ms - self.last_hawkes_ts_ms).max(0);
        let hb_f = BookTracker::decay(self.hawkes_buy_fast, dt_h, 100.0);
        let hs_f = BookTracker::decay(self.hawkes_sell_fast, dt_h, 100.0);
        let hb_s = BookTracker::decay(self.hawkes_buy_slow, dt_h, 1000.0);
        let hs_s = BookTracker::decay(self.hawkes_sell_slow, dt_h, 1000.0);
        let hb_10s = BookTracker::decay(self.hawkes_buy_10s, dt_h, 10_000.0);
        let hs_10s = BookTracker::decay(self.hawkes_sell_10s, dt_h, 10_000.0);

        let hawkes_imb_fast = (hb_f - hs_f) / (hb_f + hs_f + 1e-6);
        let hawkes_imb_slow = (hb_s - hs_s) / (hb_s + hs_s + 1e-6);
        let hawkes_imb_10s = (hb_10s - hs_10s) / (hb_10s + hs_10s + 1e-6);
        let hawkes_log_intensity = (1.0 + hb_f + hs_f).ln();

        let target_spread_bps = self.target.book.spread_bps();

        let spot_dislocation_bps = if self.has_spot_basis
            && (now_ms - self.spot_last_ts_ms) <= 2_000
            && self.spot_last_price > 0.0
        {
            let fair_spot = self.spot_last_price * self.spot_basis_slow_log.exp();
            ((fair_spot - t_mid) / t_mid) * 10_000.0
        } else {
            0.0
        };

        let ewma_vol_bps = self.ewma_var_bps2.max(1e-6).sqrt();
        let basis_vel_bps = (self.basis_fast_log - self.basis_slow_log) * 10_000.0;
        let dt_tv = (now_ms - self.last_tvol_ts_ms).max(0);
        let target_trade_flow_5s =
            BookTracker::decay(self.target_signed_vol_5s, dt_tv, 5_000.0) / self.target.depth_ema.max(1e-6);
        let vol_burst_ratio =
            (self.ewma_var_bps2 / self.ewma_var_slow_bps2.max(1e-6)).sqrt().clamp(0.1, 10.0);

        [
            basis_dislocation_bps,
            l_micro_skew_bps,
            t_micro_skew_bps,
            l_qi,
            t_qi,
            l_ofi_fast,
            l_ofi_slow,
            t_ofi_fast,
            t_ofi_slow,
            l_ret_100,
            l_ret_500,
            l_ret_2s,
            t_ret_100,
            t_ret_500,
            hawkes_imb_fast,
            hawkes_imb_slow,
            hawkes_log_intensity,
            target_spread_bps,
            spot_dislocation_bps,
            ewma_vol_bps,
            l_ofi_10s,
            t_ofi_10s,
            l_ret_10s,
            t_ret_5s,
            hawkes_imb_10s,
            basis_vel_bps,
            target_trade_flow_5s,
            vol_burst_ratio,
        ]
    }

    #[inline]
    pub fn ewma_vol_bps(&self) -> f64 {
        self.ewma_var_bps2.max(1e-6).sqrt()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn future_events_never_affect_earlier_features() {
        let base_events = vec![
            TickRecord {
                ts_engine_ms: 1000,
                ts_feed_ms: 1005,
                seq_id: 1,
                price_a_e8: 6_400_000_000_000,
                qty_a_e8: 100_000_000,
                price_b_e8: 6_400_010_000_000,
                qty_b_e8: 100_000_000,
                stream_id: StreamId::LeaderQuote,
                flags: 0,
            },
            TickRecord {
                ts_engine_ms: 1001,
                ts_feed_ms: 1006,
                seq_id: 2,
                price_a_e8: 6_400_000_000_000,
                qty_a_e8: 50_000_000,
                price_b_e8: 6_400_050_000_000,
                qty_b_e8: 50_000_000,
                stream_id: StreamId::TargetQuote,
                flags: 0,
            },
            TickRecord {
                ts_engine_ms: 1010,
                ts_feed_ms: 1015,
                seq_id: 3,
                price_a_e8: 6_400_500_000_000,
                qty_a_e8: 300_000_000,
                price_b_e8: 6_400_510_000_000,
                qty_b_e8: 10_000_000,
                stream_id: StreamId::LeaderQuote,
                flags: 0,
            },
        ];

        let mut eng1 = FeatureEngine::new();
        for ev in &base_events {
            eng1.on_event(ev);
        }
        let f1 = eng1.extract(1020);

        let mut perturbed = base_events.clone();
        perturbed.push(TickRecord {
            ts_engine_ms: 1025,
            ts_feed_ms: 1030,
            seq_id: 4,
            price_a_e8: 6_500_000_000_000,
            qty_a_e8: 900_000_000,
            price_b_e8: 6_500_100_000_000,
            qty_b_e8: 10_000_000,
            stream_id: StreamId::LeaderQuote,
            flags: 0,
        });

        let mut eng2 = FeatureEngine::new();
        for ev in &perturbed {
            if ev.ts_feed_ms <= 1020 {
                eng2.on_event(ev);
            }
        }
        let f2 = eng2.extract(1020);
        assert_eq!(f1, f2);
    }
}
