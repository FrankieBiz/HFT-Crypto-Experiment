use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::types::{notional_e8, BookState, OrderKind, Side, SCALE_I128};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RiskConfig {
    pub initial_capital_usd: f64,
    pub max_position_notional_usd: f64,
    pub max_order_notional_usd: f64,
    pub max_daily_loss_usd: f64,
    pub max_feed_stale_ms: i64,
    pub max_orders_per_sec: usize,
}

impl Default for RiskConfig {
    fn default() -> Self {
        Self {
            initial_capital_usd: 25_000.0,
            max_position_notional_usd: 15_000.0,
            max_order_notional_usd: 5_000.0,
            max_daily_loss_usd: 500.0,
            max_feed_stale_ms: 2_000,
            max_orders_per_sec: 40,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum RiskRejectReason {
    Halted,
    StaleOrInvalidBook,
    MaxOrderNotional,
    MaxPositionExposure,
    RateLimitExceeded,
    DailyLossLimit,
}

#[derive(Debug, Clone)]
pub struct AuditJournal {
    pub chain_hex: String,
    pub entry_count: u64,
}

impl Default for AuditJournal {
    fn default() -> Self {
        Self::new()
    }
}

impl AuditJournal {
    pub fn new() -> Self {
        Self {
            chain_hex: "0000000000000000000000000000000000000000000000000000000000000000".into(),
            entry_count: 0,
        }
    }

    pub fn record(&mut self, ts_ms: i64, tag: &str, detail: &str) {
        let mut hasher = Sha256::new();
        hasher.update(self.chain_hex.as_bytes());
        hasher.update(ts_ms.to_le_bytes());
        hasher.update(tag.as_bytes());
        hasher.update(detail.as_bytes());
        self.chain_hex = format!("{:x}", hasher.finalize());
        self.entry_count += 1;
    }
}

#[derive(Debug, Clone)]
pub struct RiskGuard {
    pub cfg: RiskConfig,
    pub halted: bool,
    pub halt_reason: Option<String>,
    pub equity_peak_usd: f64,
    pub orders_rejected: u64,
    pub rate_rejects: u64,
    pub exposure_rejects: u64,
    pub stale_halts: u64,
    recent_order_ts_ms: std::collections::VecDeque<i64>,
    pub journal: AuditJournal,
}

impl RiskGuard {
    pub fn new(cfg: RiskConfig) -> Self {
        let peak = cfg.initial_capital_usd;
        Self {
            cfg,
            halted: false,
            halt_reason: None,
            equity_peak_usd: peak,
            orders_rejected: 0,
            rate_rejects: 0,
            exposure_rejects: 0,
            stale_halts: 0,
            recent_order_ts_ms: std::collections::VecDeque::with_capacity(128),
            journal: AuditJournal::new(),
        }
    }

    pub fn update_equity_and_check_loss(&mut self, ts_ms: i64, equity_usd: f64) -> bool {
        if equity_usd > self.equity_peak_usd {
            self.equity_peak_usd = equity_usd;
        }
        let drawdown = self.equity_peak_usd - equity_usd;
        let loss_from_start = self.cfg.initial_capital_usd - equity_usd;
        if !self.halted && (drawdown >= self.cfg.max_daily_loss_usd || loss_from_start >= self.cfg.max_daily_loss_usd) {
            self.halted = true;
            self.halt_reason = Some(format!(
                "DAILY_LOSS_LIMIT(eq={equity_usd:.2}, peak={:.2})",
                self.equity_peak_usd
            ));
            self.journal.record(ts_ms, "HALT", self.halt_reason.as_deref().unwrap_or(""));
            return true;
        }
        false
    }

    pub fn check_feed_health(&mut self, now_ms: i64, target_book: &BookState, leader_book: &BookState) -> bool {
        if !target_book.is_valid() || !leader_book.is_valid() {
            return false;
        }
        let t_age = now_ms - target_book.ts_feed_ms;
        let l_age = now_ms - leader_book.ts_feed_ms;
        if t_age > self.cfg.max_feed_stale_ms || l_age > self.cfg.max_feed_stale_ms {
            self.stale_halts += 1;
            self.journal
                .record(now_ms, "STALE_FEED", &format!("t_age={t_age},l_age={l_age}"));
            return false;
        }
        true
    }

    #[allow(clippy::too_many_arguments)]
    pub fn check_order(
        &mut self,
        now_ms: i64,
        side: Side,
        kind: OrderKind,
        price_e8: i64,
        qty_e8: i64,
        position_e8: i64,
        open_buy_qty_e8: i64,
        open_sell_qty_e8: i64,
        target_book: &BookState,
        leader_book: &BookState,
        allow_exit_while_halted: bool,
    ) -> Result<(), RiskRejectReason> {
        let is_reducing = (position_e8 > 0
            && side == Side::Sell
            && open_sell_qty_e8 + qty_e8 <= position_e8)
            || (position_e8 < 0
                && side == Side::Buy
                && open_buy_qty_e8 + qty_e8 <= -position_e8);

        if self.halted && !(allow_exit_while_halted && is_reducing && kind == OrderKind::IocTaker) {
            self.orders_rejected += 1;
            return Err(RiskRejectReason::Halted);
        }

        if !self.check_feed_health(now_ms, target_book, leader_book) {
            self.orders_rejected += 1;
            return Err(RiskRejectReason::StaleOrInvalidBook);
        }

        let ord_notional_usd = (notional_e8(price_e8, qty_e8) as f64) / (SCALE_I128 as f64);
        if ord_notional_usd > self.cfg.max_order_notional_usd + 1e-6 || qty_e8 <= 0 || price_e8 <= 0 {
            self.orders_rejected += 1;
            return Err(RiskRejectReason::MaxOrderNotional);
        }

        // Worst-case projected position if all open orders on this side + new order fill
        let worst_pos_e8 = match side {
            Side::Buy => position_e8 + open_buy_qty_e8 + qty_e8,
            Side::Sell => position_e8 - open_sell_qty_e8 - qty_e8,
        };
        let worst_notional_usd =
            (notional_e8(price_e8, worst_pos_e8.abs()) as f64) / (SCALE_I128 as f64);
        if !is_reducing && worst_notional_usd > self.cfg.max_position_notional_usd + 1e-6 {
            self.orders_rejected += 1;
            self.exposure_rejects += 1;
            return Err(RiskRejectReason::MaxPositionExposure);
        }

        while let Some(&ts) = self.recent_order_ts_ms.front() {
            if now_ms - ts >= 1_000 {
                self.recent_order_ts_ms.pop_front();
            } else {
                break;
            }
        }
        if self.recent_order_ts_ms.len() >= self.cfg.max_orders_per_sec && !is_reducing {
            self.orders_rejected += 1;
            self.rate_rejects += 1;
            return Err(RiskRejectReason::RateLimitExceeded);
        }
        self.recent_order_ts_ms.push_back(now_ms);
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::types::SCALE;

    #[test]
    fn risk_guard_blocks_oversized_exposure_and_stale_feeds() {
        let cfg = RiskConfig {
            initial_capital_usd: 10_000.0,
            max_position_notional_usd: 5_000.0,
            max_order_notional_usd: 3_000.0,
            max_daily_loss_usd: 200.0,
            max_feed_stale_ms: 500,
            max_orders_per_sec: 10,
        };
        let mut rg = RiskGuard::new(cfg);
        let b = BookState {
            bid_e8: 100 * SCALE,
            bid_qty_e8: 10 * SCALE,
            ask_e8: 101 * SCALE,
            ask_qty_e8: 10 * SCALE,
            ts_engine_ms: 1000,
            ts_feed_ms: 1005,
            update_id: 1,
        };
        // 30 * $100 = $3000 -> ok; with 25 open buy ($2500) -> $5500 > $5000 -> reject
        assert!(rg
            .check_order(1010, Side::Buy, OrderKind::PostOnlyLimit, 100 * SCALE, 30 * SCALE, 0, 0, 0, &b, &b, false)
            .is_ok());
        assert_eq!(
            rg.check_order(1010, Side::Buy, OrderKind::PostOnlyLimit, 100 * SCALE, 30 * SCALE, 0, 25 * SCALE, 0, &b, &b, false),
            Err(RiskRejectReason::MaxPositionExposure)
        );
        assert_eq!(
            rg.check_order(2000, Side::Buy, OrderKind::PostOnlyLimit, 100 * SCALE, 10 * SCALE, 0, 0, 0, &b, &b, false),
            Err(RiskRejectReason::StaleOrInvalidBook)
        );
        // Holding +20*SCALE with open_sell=15*SCALE; another Sell of 10*SCALE would flip past 0,
        // and with open_sell=40*SCALE + 10*SCALE on top of +20*SCALE -> worst = -30*SCALE ($3000) ok,
        // whereas open_sell=65*SCALE + 10*SCALE -> worst = -55*SCALE ($5500 > $5000) MUST reject!
        assert_eq!(
            rg.check_order(1010, Side::Sell, OrderKind::PostOnlyLimit, 100 * SCALE, 10 * SCALE, 20 * SCALE, 0, 65 * SCALE, &b, &b, false),
            Err(RiskRejectReason::MaxPositionExposure)
        );
    }
}
