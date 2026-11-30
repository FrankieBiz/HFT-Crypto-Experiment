use serde::{Deserialize, Serialize};

pub const SCALE: i64 = 100_000_000;
pub const SCALE_I128: i128 = 100_000_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[repr(u8)]
pub enum StreamId {
    TargetQuote = 0,
    TargetTrade = 1,
    LeaderQuote = 2,
    LeaderTrade = 3,
    SpotTrade = 4,
}

impl StreamId {
    pub fn from_u8(v: u8) -> Result<Self, String> {
        match v {
            0 => Ok(Self::TargetQuote),
            1 => Ok(Self::TargetTrade),
            2 => Ok(Self::LeaderQuote),
            3 => Ok(Self::LeaderTrade),
            4 => Ok(Self::SpotTrade),
            _ => Err(format!("invalid stream_id: {v}")),
        }
    }

    pub fn sort_rank(self) -> u8 {
        // At equal matching-engine timestamps, process trades before resulting BBO updates
        // if same-millisecond, or keep deterministic stream order:
        // LeaderTrade(0) -> LeaderQuote(1) -> SpotTrade(2) -> TargetTrade(3) -> TargetQuote(4)
        match self {
            Self::LeaderTrade => 0,
            Self::LeaderQuote => 1,
            Self::SpotTrade => 2,
            Self::TargetTrade => 3,
            Self::TargetQuote => 4,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum Side {
    Buy,
    Sell,
}

impl Side {
    pub fn sign(self) -> i64 {
        match self {
            Self::Buy => 1,
            Self::Sell => -1,
        }
    }

    pub fn opposite(self) -> Self {
        match self {
            Self::Buy => Self::Sell,
            Self::Sell => Self::Buy,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum OrderKind {
    PostOnlyLimit,
    IocTaker,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TickRecord {
    pub ts_engine_ms: i64,
    pub ts_feed_ms: i64,
    pub seq_id: u64,
    pub price_a_e8: i64,
    pub qty_a_e8: i64,
    pub price_b_e8: i64,
    pub qty_b_e8: i64,
    pub stream_id: StreamId,
    pub flags: u8,
}

impl TickRecord {
    pub const SIZE: usize = 64;

    #[inline]
    pub fn is_buyer_maker(&self) -> bool {
        (self.flags & 1) != 0
    }

    #[inline]
    pub fn sort_key(&self) -> (i64, u8, u64) {
        (self.ts_engine_ms, self.stream_id.sort_rank(), self.seq_id)
    }

    pub fn to_le_bytes(&self) -> [u8; Self::SIZE] {
        let mut buf = [0u8; Self::SIZE];
        buf[0..8].copy_from_slice(&self.ts_engine_ms.to_le_bytes());
        buf[8..16].copy_from_slice(&self.ts_feed_ms.to_le_bytes());
        buf[16..24].copy_from_slice(&self.seq_id.to_le_bytes());
        buf[24..32].copy_from_slice(&self.price_a_e8.to_le_bytes());
        buf[32..40].copy_from_slice(&self.qty_a_e8.to_le_bytes());
        buf[40..48].copy_from_slice(&self.price_b_e8.to_le_bytes());
        buf[48..56].copy_from_slice(&self.qty_b_e8.to_le_bytes());
        buf[56] = self.stream_id as u8;
        buf[57] = self.flags;
        buf
    }

    pub fn from_le_bytes(buf: &[u8; Self::SIZE]) -> Result<Self, String> {
        let stream_id = StreamId::from_u8(buf[56])?;
        Ok(Self {
            ts_engine_ms: i64::from_le_bytes(buf[0..8].try_into().unwrap()),
            ts_feed_ms: i64::from_le_bytes(buf[8..16].try_into().unwrap()),
            seq_id: u64::from_le_bytes(buf[16..24].try_into().unwrap()),
            price_a_e8: i64::from_le_bytes(buf[24..32].try_into().unwrap()),
            qty_a_e8: i64::from_le_bytes(buf[32..40].try_into().unwrap()),
            price_b_e8: i64::from_le_bytes(buf[40..48].try_into().unwrap()),
            qty_b_e8: i64::from_le_bytes(buf[48..56].try_into().unwrap()),
            stream_id,
            flags: buf[57],
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TapeHeader {
    pub version: u32,
    pub tick_size_e8: i64,
    pub lot_size_e8: i64,
    pub record_count: u64,
    pub start_ts_ms: i64,
    pub end_ts_ms: i64,
    pub default_trade_feed_offset_ms: i64,
}

impl TapeHeader {
    pub const MAGIC: [u8; 8] = *b"ISONADE1";
    pub const SIZE: usize = 64;

    pub fn to_le_bytes(&self) -> [u8; Self::SIZE] {
        let mut buf = [0u8; Self::SIZE];
        buf[0..8].copy_from_slice(&Self::MAGIC);
        buf[8..12].copy_from_slice(&self.version.to_le_bytes());
        buf[16..24].copy_from_slice(&self.tick_size_e8.to_le_bytes());
        buf[24..32].copy_from_slice(&self.lot_size_e8.to_le_bytes());
        buf[32..40].copy_from_slice(&self.record_count.to_le_bytes());
        buf[40..48].copy_from_slice(&self.start_ts_ms.to_le_bytes());
        buf[48..56].copy_from_slice(&self.end_ts_ms.to_le_bytes());
        buf[56..64].copy_from_slice(&self.default_trade_feed_offset_ms.to_le_bytes());
        buf
    }

    pub fn from_le_bytes(buf: &[u8; Self::SIZE]) -> Result<Self, String> {
        if buf[0..8] != Self::MAGIC {
            return Err("invalid .htick magic header".into());
        }
        let version = u32::from_le_bytes(buf[8..12].try_into().unwrap());
        if version != 1 {
            return Err(format!("unsupported .htick version: {version}"));
        }
        Ok(Self {
            version,
            tick_size_e8: i64::from_le_bytes(buf[16..24].try_into().unwrap()),
            lot_size_e8: i64::from_le_bytes(buf[24..32].try_into().unwrap()),
            record_count: u64::from_le_bytes(buf[32..40].try_into().unwrap()),
            start_ts_ms: i64::from_le_bytes(buf[40..48].try_into().unwrap()),
            end_ts_ms: i64::from_le_bytes(buf[48..56].try_into().unwrap()),
            default_trade_feed_offset_ms: i64::from_le_bytes(buf[56..64].try_into().unwrap()),
        })
    }
}

#[derive(Debug, Clone, Copy, Default)]
pub struct BookState {
    pub bid_e8: i64,
    pub bid_qty_e8: i64,
    pub ask_e8: i64,
    pub ask_qty_e8: i64,
    pub ts_engine_ms: i64,
    pub ts_feed_ms: i64,
    pub update_id: u64,
}

impl BookState {
    #[inline]
    pub fn is_valid(&self) -> bool {
        self.bid_e8 > 0
            && self.ask_e8 > self.bid_e8
            && self.bid_qty_e8 > 0
            && self.ask_qty_e8 > 0
    }

    #[inline]
    pub fn mid_f64(&self) -> f64 {
        0.5 * ((self.bid_e8 + self.ask_e8) as f64) / (SCALE as f64)
    }

    #[inline]
    pub fn mid_e8(&self) -> i64 {
        (self.bid_e8 + self.ask_e8) / 2
    }

    #[inline]
    pub fn spread_bps(&self) -> f64 {
        if !self.is_valid() {
            return 0.0;
        }
        let spread = (self.ask_e8 - self.bid_e8) as f64;
        let mid = 0.5 * ((self.bid_e8 + self.ask_e8) as f64);
        (spread / mid) * 10_000.0
    }

    #[inline]
    pub fn microprice_f64(&self) -> f64 {
        if !self.is_valid() {
            return 0.0;
        }
        let bq = self.bid_qty_e8 as f64;
        let aq = self.ask_qty_e8 as f64;
        let denom = bq + aq;
        if denom <= 0.0 {
            return self.mid_f64();
        }
        ((self.bid_e8 as f64 * aq + self.ask_e8 as f64 * bq) / denom) / (SCALE as f64)
    }

    #[inline]
    pub fn queue_imbalance(&self) -> f64 {
        let bq = self.bid_qty_e8 as f64;
        let aq = self.ask_qty_e8 as f64;
        let denom = bq + aq;
        if denom <= 0.0 {
            0.0
        } else {
            (bq - aq) / denom
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
pub struct FeeSchedule {
    /// Maker fee in bps (negative means maker rebate). e.g. 0.0 for Binance USDC Perp VIP0.
    pub maker_bps: f64,
    /// Taker fee in bps. e.g. 4.0 for Binance USDC Perp VIP0, 5.0 for USDT VIP0.
    pub taker_bps: f64,
}

impl FeeSchedule {
    pub fn fee_e8(&self, notional_e8: i128, is_maker: bool) -> i128 {
        let bps = if is_maker {
            self.maker_bps
        } else {
            self.taker_bps
        };
        // 1 bps = 1e-4 -> ppb = bps * 1e5
        let ppb = (bps * 100_000.0).round() as i128;
        let abs_notional = notional_e8.abs();
        if ppb >= 0 {
            (abs_notional * ppb + 500_000_000) / 1_000_000_000
        } else {
            -((abs_notional * (-ppb) + 500_000_000) / 1_000_000_000)
        }
    }
}

#[inline]
pub fn notional_e8(price_e8: i64, qty_e8: i64) -> i128 {
    (price_e8 as i128 * qty_e8 as i128) / SCALE_I128
}

#[inline]
pub fn round_to_tick_down(price_e8: i64, tick_size_e8: i64) -> i64 {
    if tick_size_e8 <= 0 {
        return price_e8;
    }
    (price_e8 / tick_size_e8) * tick_size_e8
}

#[inline]
pub fn round_to_tick_up(price_e8: i64, tick_size_e8: i64) -> i64 {
    if tick_size_e8 <= 0 {
        return price_e8;
    }
    let rem = price_e8 % tick_size_e8;
    if rem == 0 {
        price_e8
    } else {
        price_e8 + (tick_size_e8 - rem)
    }
}

#[inline]
pub fn round_lot_down(qty_e8: i64, lot_size_e8: i64) -> i64 {
    if lot_size_e8 <= 0 {
        return qty_e8;
    }
    (qty_e8 / lot_size_e8) * lot_size_e8
}

/// Parses an ASCII decimal string (e.g. "64027.10000000" or "0.003") into exact 1e-8 scaled integer.
pub fn parse_fixed_e8(raw: &str) -> Result<i64, String> {
    let s = raw.trim();
    if s.is_empty() {
        return Err("empty decimal string".into());
    }
    let (neg, body) = if let Some(rest) = s.strip_prefix('-') {
        (true, rest)
    } else if let Some(rest) = s.strip_prefix('+') {
        (false, rest)
    } else {
        (false, s)
    };
    if body.is_empty() {
        return Err(format!("invalid decimal: {raw}"));
    }
    let (int_part, frac_part) = match body.split_once('.') {
        Some((i, f)) => (i, f),
        None => (body, ""),
    };
    if int_part.is_empty() && frac_part.is_empty() {
        return Err(format!("invalid decimal: {raw}"));
    }
    let whole: i64 = if int_part.is_empty() {
        0
    } else {
        int_part
            .parse::<i64>()
            .map_err(|_| format!("invalid integer part in {raw}"))?
    };
    let mut frac_scaled: i64 = 0;
    let mut weight: i64 = 10_000_000;
    for (idx, b) in frac_part.bytes().enumerate() {
        if !b.is_ascii_digit() {
            return Err(format!("invalid fractional digit in {raw}"));
        }
        if idx < 8 {
            frac_scaled += ((b - b'0') as i64) * weight;
            weight /= 10;
        }
    }
    let combined = whole
        .checked_mul(SCALE)
        .and_then(|v| v.checked_add(frac_scaled))
        .ok_or_else(|| format!("fixed_e8 overflow for {raw}"))?;
    Ok(if neg { -combined } else { combined })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_fixed_e8_handles_varied_decimals() {
        assert_eq!(parse_fixed_e8("64027.10000000").unwrap(), 6_402_710_000_000);
        assert_eq!(parse_fixed_e8("0.003").unwrap(), 300_000);
        assert_eq!(parse_fixed_e8("172.73900000").unwrap(), 17_273_900_000);
        assert_eq!(parse_fixed_e8("-0.00000001").unwrap(), -1);
        assert_eq!(parse_fixed_e8("42").unwrap(), 4_200_000_000);
    }

    #[test]
    fn tick_record_roundtrip_le() {
        let rec = TickRecord {
            ts_engine_ms: 1711238400022,
            ts_feed_ms: 1711238400029,
            seq_id: 4264349177811,
            price_a_e8: 6_402_710_000_000,
            qty_a_e8: 300_000,
            price_b_e8: 6_402_790_000_000,
            qty_b_e8: 2_200_000,
            stream_id: StreamId::TargetQuote,
            flags: 1,
        };
        let bytes = rec.to_le_bytes();
        let decoded = TickRecord::from_le_bytes(&bytes).unwrap();
        assert_eq!(rec, decoded);
        assert!(decoded.is_buyer_maker());
    }

    #[test]
    fn fee_calculation_is_exact_integer() {
        let sched = FeeSchedule {
            maker_bps: 0.0,
            taker_bps: 4.0,
        };
        let not = notional_e8(5_000_000_000_000, 100_000_000); // $50,000 * 1.0
        assert_eq!(not, 5_000_000_000_000);
        assert_eq!(sched.fee_e8(not, true), 0);
        assert_eq!(sched.fee_e8(not, false), 2_000_000_000); // $20.00
    }
}
