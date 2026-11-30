use std::collections::BTreeMap;
use std::fs::File;
use std::io::{BufRead, BufReader, BufWriter, Write};
use std::path::Path;

use flate2::read::GzDecoder;
use serde::Deserialize;
use zip::ZipArchive;

use crate::ingest::{parse_agg_trades_csv, verify_zip_checksum_if_present, IngestReport};
use crate::types::{parse_fixed_e8, StreamId, TapeHeader, TickRecord};

#[derive(Debug, Deserialize)]
struct BybitObMsg<'a> {
    #[serde(rename = "type")]
    kind: &'a str,
    ts: i64,
    #[serde(default)]
    cts: Option<i64>,
    data: BybitObData<'a>,
}

#[derive(Debug, Deserialize)]
struct BybitObData<'a> {
    #[serde(borrow)]
    b: Vec<[&'a str; 2]>,
    #[serde(borrow)]
    a: Vec<[&'a str; 2]>,
    #[serde(default)]
    u: u64,
    #[serde(default)]
    seq: u64,
}

#[derive(Debug, Clone)]
pub struct BybitIngestSpec {
    pub target_ob200_zips: Vec<String>,
    pub target_trade_gzs: Vec<String>,
    pub leader_trade_zips: Vec<String>,
    pub spot_trade_zips: Vec<String>,
    pub tick_size_e8: i64,
    pub lot_size_e8: i64,
    pub verify_checksums: bool,
    pub default_trade_feed_offset_ms: i64,
}

pub fn parse_bybit_ob200_reader<R: BufRead>(
    reader: R,
    out: &mut Vec<TickRecord>,
    ser_diffs: &mut Vec<i64>,
) -> Result<u64, String> {
    let mut bids: BTreeMap<i64, i64> = BTreeMap::new();
    let mut asks: BTreeMap<i64, i64> = BTreeMap::new();
    let mut prev_bbo: Option<(i64, i64, i64, i64)> = None;
    let mut emitted = 0u64;

    for (idx, line_res) in reader.lines().enumerate() {
        let line = line_res.map_err(|e| format!("bybit ob200 read err line {}: {e}", idx + 1))?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let msg: BybitObMsg<'_> = serde_json::from_str(trimmed)
            .map_err(|e| format!("bybit ob200 json err line {}: {e}", idx + 1))?;
        if msg.kind == "snapshot" {
            bids.clear();
            asks.clear();
        }
        for [px_s, qty_s] in msg.data.b {
            let px = parse_fixed_e8(px_s)?;
            let qty = parse_fixed_e8(qty_s)?;
            if qty <= 0 {
                bids.remove(&px);
            } else {
                bids.insert(px, qty);
            }
        }
        for [px_s, qty_s] in msg.data.a {
            let px = parse_fixed_e8(px_s)?;
            let qty = parse_fixed_e8(qty_s)?;
            if qty <= 0 {
                asks.remove(&px);
            } else {
                asks.insert(px, qty);
            }
        }
        if let (Some((&bid_e8, &bid_qty_e8)), Some((&ask_e8, &ask_qty_e8))) =
            (bids.iter().next_back(), asks.iter().next())
        {
            if bid_e8 > 0 && ask_e8 > bid_e8 && bid_qty_e8 > 0 && ask_qty_e8 > 0 {
                let bbo = (bid_e8, bid_qty_e8, ask_e8, ask_qty_e8);
                if prev_bbo != Some(bbo) {
                    prev_bbo = Some(bbo);
                    let ts_engine = msg.cts.unwrap_or(msg.ts);
                    let ts_feed = msg.ts.max(ts_engine);
                    if ser_diffs.len() < 100_000 {
                        ser_diffs.push(ts_feed - ts_engine);
                    }
                    let seq_id = if msg.data.seq > 0 {
                        msg.data.seq
                    } else {
                        msg.data.u
                    };
                    out.push(TickRecord {
                        ts_engine_ms: ts_engine,
                        ts_feed_ms: ts_feed,
                        seq_id,
                        price_a_e8: bid_e8,
                        qty_a_e8: bid_qty_e8,
                        price_b_e8: ask_e8,
                        qty_b_e8: ask_qty_e8,
                        stream_id: StreamId::TargetQuote,
                        flags: 0,
                    });
                    emitted += 1;
                }
            }
        }
    }
    Ok(emitted)
}

pub fn parse_bybit_trades_csv<R: BufRead>(
    reader: R,
    feed_offset_ms: i64,
    out: &mut Vec<TickRecord>,
) -> Result<u64, String> {
    let mut count = 0u64;
    for (idx, line_res) in reader.lines().enumerate() {
        let line = line_res.map_err(|e| format!("bybit trades read err: {e}"))?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        if idx == 0 && trimmed.starts_with("timestamp") {
            continue;
        }
        let mut parts = trimmed.split(',');
        let ts_str = parts.next().ok_or("missing timestamp")?;
        let _sym = parts.next().ok_or("missing symbol")?;
        let side_str = parts.next().ok_or("missing side")?;
        let size_str = parts.next().ok_or("missing size")?;
        let price_str = parts.next().ok_or("missing price")?;

        let ts_sec: f64 = ts_str
            .trim()
            .parse()
            .map_err(|_| format!("bad bybit ts: {ts_str}"))?;
        let ts_engine_ms = (ts_sec * 1000.0).round() as i64;
        let qty_e8 = parse_fixed_e8(size_str)?;
        let price_e8 = parse_fixed_e8(price_str)?;
        // Bybit side is aggressor side: "Sell" means seller hit bid (is_buyer_maker = true)
        let is_buyer_maker = side_str.trim().eq_ignore_ascii_case("sell");
        if price_e8 <= 0 || qty_e8 <= 0 {
            continue;
        }
        out.push(TickRecord {
            ts_engine_ms,
            ts_feed_ms: ts_engine_ms + feed_offset_ms.max(0),
            seq_id: count + 1,
            price_a_e8: price_e8,
            qty_a_e8: qty_e8,
            price_b_e8: 0,
            qty_b_e8: 0,
            stream_id: StreamId::TargetTrade,
            flags: u8::from(is_buyer_maker),
        });
        count += 1;
    }
    Ok(count)
}

/// Synthesizes causal LeaderQuote updates from Binance Futures aggTrades when historical L1 bookTicker is unavailable.
fn synthesize_leader_quotes_from_trades(
    trades: &[TickRecord],
    tick_size_e8: i64,
    out: &mut Vec<TickRecord>,
) -> u64 {
    let mut bid_e8 = 0i64;
    let mut bid_qty_e8 = 0i64;
    let mut ask_e8 = 0i64;
    let mut ask_qty_e8 = 0i64;
    let mut emitted = 0u64;

    for tr in trades {
        if tr.stream_id != StreamId::LeaderTrade {
            continue;
        }
        if tr.is_buyer_maker() {
            bid_e8 = tr.price_a_e8;
            bid_qty_e8 = tr.qty_a_e8;
            if ask_e8 <= bid_e8 {
                ask_e8 = bid_e8 + tick_size_e8.max(1);
                if ask_qty_e8 <= 0 {
                    ask_qty_e8 = bid_qty_e8;
                }
            }
        } else {
            ask_e8 = tr.price_a_e8;
            ask_qty_e8 = tr.qty_a_e8;
            if bid_e8 <= 0 || bid_e8 >= ask_e8 {
                bid_e8 = (ask_e8 - tick_size_e8.max(1)).max(1);
                if bid_qty_e8 <= 0 {
                    bid_qty_e8 = ask_qty_e8;
                }
            }
        }
        if bid_e8 > 0 && ask_e8 > bid_e8 && bid_qty_e8 > 0 && ask_qty_e8 > 0 {
            out.push(TickRecord {
                ts_engine_ms: tr.ts_engine_ms,
                ts_feed_ms: tr.ts_feed_ms,
                seq_id: tr.seq_id,
                price_a_e8: bid_e8,
                qty_a_e8: bid_qty_e8,
                price_b_e8: ask_e8,
                qty_b_e8: ask_qty_e8,
                stream_id: StreamId::LeaderQuote,
                flags: 0,
            });
            emitted += 1;
        }
    }
    emitted
}

pub fn ingest_bybit_cross_to_htick(
    spec: &BybitIngestSpec,
    output_path: &Path,
) -> Result<IngestReport, String> {
    let mut records = Vec::with_capacity(1_000_000);
    let mut ser_diffs = Vec::with_capacity(100_000);
    let mut target_quotes = 0u64;
    let mut checksums_verified = 0usize;

    for p in &spec.target_ob200_zips {
        let file = File::open(p).map_err(|e| format!("open {p}: {e}"))?;
        let mut archive = ZipArchive::new(file).map_err(|e| format!("zip {p}: {e}"))?;
        let entry = archive.by_index(0).map_err(|e| format!("zip entry {p}: {e}"))?;
        target_quotes += parse_bybit_ob200_reader(
            BufReader::with_capacity(1 << 20, entry),
            &mut records,
            &mut ser_diffs,
        )?;
    }

    let median_feed_ser_ms = if ser_diffs.is_empty() {
        spec.default_trade_feed_offset_ms
    } else {
        ser_diffs.sort_unstable();
        ser_diffs[ser_diffs.len() / 2]
    };

    let mut target_trades = 0u64;
    for p in &spec.target_trade_gzs {
        let file = File::open(p).map_err(|e| format!("open {p}: {e}"))?;
        let dec = GzDecoder::new(file);
        target_trades += parse_bybit_trades_csv(
            BufReader::with_capacity(1 << 20, dec),
            median_feed_ser_ms,
            &mut records,
        )?;
    }

    let mut leader_raw = Vec::with_capacity(500_000);
    let mut leader_trades = 0u64;
    for p in &spec.leader_trade_zips {
        let path = Path::new(p);
        if spec.verify_checksums && verify_zip_checksum_if_present(path)? {
            checksums_verified += 1;
        }
        let file = File::open(path).map_err(|e| format!("open {p}: {e}"))?;
        let mut archive = ZipArchive::new(file).map_err(|e| format!("zip {p}: {e}"))?;
        let entry = archive.by_index(0).map_err(|e| format!("zip entry {p}: {e}"))?;
        leader_trades += parse_agg_trades_csv(
            BufReader::with_capacity(1 << 20, entry),
            StreamId::LeaderTrade,
            median_feed_ser_ms,
            &mut leader_raw,
        )?;
    }
    leader_raw.sort_unstable_by_key(|r| r.sort_key());
    let leader_quotes = synthesize_leader_quotes_from_trades(&leader_raw, spec.tick_size_e8, &mut records);
    records.extend(leader_raw);

    let mut spot_trades = 0u64;
    for p in &spec.spot_trade_zips {
        let path = Path::new(p);
        if spec.verify_checksums && verify_zip_checksum_if_present(path)? {
            checksums_verified += 1;
        }
        let file = File::open(path).map_err(|e| format!("open {p}: {e}"))?;
        let mut archive = ZipArchive::new(file).map_err(|e| format!("zip {p}: {e}"))?;
        let entry = archive.by_index(0).map_err(|e| format!("zip entry {p}: {e}"))?;
        spot_trades += parse_agg_trades_csv(
            BufReader::with_capacity(1 << 20, entry),
            StreamId::SpotTrade,
            median_feed_ser_ms,
            &mut records,
        )?;
    }

    if records.is_empty() {
        return Err("no records parsed during bybit ingest".into());
    }
    records.sort_unstable_by_key(|r| r.sort_key());
    let start_ts_ms = records.first().unwrap().ts_engine_ms;
    let end_ts_ms = records.last().unwrap().ts_engine_ms;
    let header = TapeHeader {
        version: 1,
        tick_size_e8: spec.tick_size_e8,
        lot_size_e8: spec.lot_size_e8,
        record_count: records.len() as u64,
        start_ts_ms,
        end_ts_ms,
        default_trade_feed_offset_ms: median_feed_ser_ms,
    };

    if let Some(parent) = output_path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    let mut writer = BufWriter::with_capacity(
        1 << 20,
        File::create(output_path).map_err(|e| e.to_string())?,
    );
    writer.write_all(&header.to_le_bytes()).map_err(|e| e.to_string())?;
    for rec in &records {
        writer.write_all(&rec.to_le_bytes()).map_err(|e| e.to_string())?;
    }
    writer.flush().map_err(|e| e.to_string())?;

    Ok(IngestReport {
        output_path: output_path.display().to_string(),
        record_count: records.len() as u64,
        target_quotes,
        target_trades,
        leader_quotes,
        leader_trades,
        spot_trades,
        median_target_feed_ser_ms: median_feed_ser_ms,
        start_ts_ms,
        end_ts_ms,
        checksums_verified,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn parses_bybit_ob200_snapshot_delta_and_trades() {
        let ob = concat!(
            r#"{"topic":"orderbook.200.SOLUSDT","type":"snapshot","ts":1795824000270,"cts":1795824000265,"data":{"s":"SOLUSDT","b":[["70.990","100.0"],["70.980","200.0"]],"a":[["71.000","50.0"]],"u":1,"seq":10}}"#,
            "\n",
            r#"{"topic":"orderbook.200.SOLUSDT","type":"delta","ts":1795824000280,"cts":1795824000275,"data":{"s":"SOLUSDT","b":[["70.990","0"]],"a":[["71.000","45.0"]],"u":2,"seq":11}}"#,
            "\n"
        );
        let mut recs = Vec::new();
        let mut diffs = Vec::new();
        let n = parse_bybit_ob200_reader(Cursor::new(ob), &mut recs, &mut diffs).unwrap();
        assert_eq!(n, 2);
        // After deleting 70.990 bid, best bid becomes 70.980
        assert_eq!(recs[1].price_a_e8, 7_098_000_000);
        assert_eq!(recs[1].price_b_e8, 7_100_000_000);
        assert_eq!(recs[1].qty_b_e8, 4_500_000_000);
        assert_eq!(diffs, vec![5, 5]);

        let tr = "timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional,RPI\n\
                  1795824000.300,SOLUSDT,Sell,12.5,70.980,MinusTick,id1,1,1,1,0\n";
        let m = parse_bybit_trades_csv(Cursor::new(tr), 5, &mut recs).unwrap();
        assert_eq!(m, 1);
        assert!(recs[2].is_buyer_maker());
        assert_eq!(recs[2].ts_engine_ms, 1795824000300);
    }
}
