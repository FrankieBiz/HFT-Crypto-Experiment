use std::fs::File;
use std::io::{BufRead, BufReader, BufWriter, Read, Write};
use std::path::Path;

use sha2::{Digest, Sha256};
use zip::ZipArchive;

use crate::types::{parse_fixed_e8, StreamId, TapeHeader, TickRecord};

#[derive(Debug, Clone)]
pub struct IngestSpec {
    pub target_book_zips: Vec<String>,
    pub target_trade_zips: Vec<String>,
    pub leader_book_zips: Vec<String>,
    pub leader_trade_zips: Vec<String>,
    pub spot_trade_zips: Vec<String>,
    pub tick_size_e8: i64,
    pub lot_size_e8: i64,
    pub verify_checksums: bool,
    pub default_trade_feed_offset_ms: i64,
}

#[derive(Debug, Clone)]
pub struct IngestReport {
    pub output_path: String,
    pub record_count: u64,
    pub target_quotes: u64,
    pub target_trades: u64,
    pub leader_quotes: u64,
    pub leader_trades: u64,
    pub spot_trades: u64,
    pub median_target_feed_ser_ms: i64,
    pub start_ts_ms: i64,
    pub end_ts_ms: i64,
    pub checksums_verified: usize,
}

pub fn verify_zip_checksum_if_present(zip_path: &Path) -> Result<bool, String> {
    let checksum_str = format!("{}.CHECKSUM", zip_path.display());
    let checksum_path = Path::new(&checksum_str);
    if !checksum_path.exists() {
        return Ok(false);
    }
    let expected_raw = std::fs::read_to_string(&checksum_path)
        .map_err(|e| format!("failed reading checksum {}: {e}", checksum_path.display()))?;
    let expected_hex = expected_raw
        .split_whitespace()
        .next()
        .ok_or_else(|| format!("empty checksum file {}", checksum_path.display()))?
        .to_ascii_lowercase();

    let mut file = File::open(zip_path)
        .map_err(|e| format!("failed opening zip {}: {e}", zip_path.display()))?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 65536];
    loop {
        let n = file
            .read(&mut buf)
            .map_err(|e| format!("failed hashing {}: {e}", zip_path.display()))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    let actual_hex = format!("{:x}", hasher.finalize());
    if actual_hex != expected_hex {
        return Err(format!(
            "SHA-256 mismatch for {}: expected {expected_hex}, got {actual_hex}",
            zip_path.display()
        ));
    }
    Ok(true)
}

#[inline]
pub fn normalize_epoch_ms(ts: i64) -> i64 {
    if ts >= 100_000_000_000_000_000 {
        ts / 1_000_000
    } else if ts >= 100_000_000_000_000 {
        ts / 1_000
    } else {
        ts
    }
}

fn parse_bool_flag(raw: &str) -> Result<bool, String> {
    let s = raw.trim();
    if s.eq_ignore_ascii_case("true") || s == "1" {
        Ok(true)
    } else if s.eq_ignore_ascii_case("false") || s == "0" {
        Ok(false)
    } else {
        Err(format!("invalid boolean: {raw}"))
    }
}

pub fn parse_book_ticker_csv<R: BufRead>(
    reader: R,
    stream_id: StreamId,
    out: &mut Vec<TickRecord>,
    ser_diffs: &mut Vec<i64>,
) -> Result<u64, String> {
    let mut count = 0u64;
    for (line_idx, line_res) in reader.lines().enumerate() {
        let line = line_res.map_err(|e| format!("read error: {e}"))?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        if line_idx == 0 && trimmed.starts_with("update_id") {
            continue;
        }
        let mut parts = trimmed.split(',');
        let seq_str = parts.next().ok_or("missing update_id")?;
        let bid_p_str = parts.next().ok_or("missing bid_price")?;
        let bid_q_str = parts.next().ok_or("missing bid_qty")?;
        let ask_p_str = parts.next().ok_or("missing ask_price")?;
        let ask_q_str = parts.next().ok_or("missing ask_qty")?;
        let tx_ms_str = parts.next().ok_or("missing transaction_time")?;
        let ev_ms_str = parts.next().unwrap_or(tx_ms_str);

        let seq_id = seq_str
            .trim()
            .parse::<u64>()
            .map_err(|_| format!("bad update_id at line {}: {seq_str}", line_idx + 1))?;
        let bid_e8 = parse_fixed_e8(bid_p_str)?;
        let bid_qty_e8 = parse_fixed_e8(bid_q_str)?;
        let ask_e8 = parse_fixed_e8(ask_p_str)?;
        let ask_qty_e8 = parse_fixed_e8(ask_q_str)?;
        let ts_engine_ms = normalize_epoch_ms(
            tx_ms_str
                .trim()
                .parse::<i64>()
                .map_err(|_| format!("bad transaction_time: {tx_ms_str}"))?,
        );
        let ts_feed_ms = normalize_epoch_ms(
            ev_ms_str
                .trim()
                .parse::<i64>()
                .map_err(|_| format!("bad event_time: {ev_ms_str}"))?,
        )
        .max(ts_engine_ms);

        if bid_e8 <= 0 || ask_e8 <= bid_e8 || bid_qty_e8 <= 0 || ask_qty_e8 <= 0 {
            continue;
        }
        if ser_diffs.len() < 100_000 {
            ser_diffs.push(ts_feed_ms - ts_engine_ms);
        }
        out.push(TickRecord {
            ts_engine_ms,
            ts_feed_ms,
            seq_id,
            price_a_e8: bid_e8,
            qty_a_e8: bid_qty_e8,
            price_b_e8: ask_e8,
            qty_b_e8: ask_qty_e8,
            stream_id,
            flags: 0,
        });
        count += 1;
    }
    Ok(count)
}

pub fn parse_agg_trades_csv<R: BufRead>(
    reader: R,
    stream_id: StreamId,
    feed_offset_ms: i64,
    out: &mut Vec<TickRecord>,
) -> Result<u64, String> {
    let mut count = 0u64;
    for (line_idx, line_res) in reader.lines().enumerate() {
        let line = line_res.map_err(|e| format!("read error: {e}"))?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        if line_idx == 0 && trimmed.starts_with("agg_trade_id") {
            continue;
        }
        let mut parts = trimmed.split(',');
        let agg_id_str = parts.next().ok_or("missing agg_trade_id")?;
        let price_str = parts.next().ok_or("missing price")?;
        let qty_str = parts.next().ok_or("missing quantity")?;
        let _first_id = parts.next().ok_or("missing first_trade_id")?;
        let _last_id = parts.next().ok_or("missing last_trade_id")?;
        let tx_ms_str = parts.next().ok_or("missing transact_time")?;
        let maker_str = parts.next().ok_or("missing is_buyer_maker")?;

        let seq_id = agg_id_str
            .trim()
            .parse::<u64>()
            .map_err(|_| format!("bad agg_trade_id: {agg_id_str}"))?;
        let price_e8 = parse_fixed_e8(price_str)?;
        let qty_e8 = parse_fixed_e8(qty_str)?;
        let ts_engine_ms = normalize_epoch_ms(
            tx_ms_str
                .trim()
                .parse::<i64>()
                .map_err(|_| format!("bad transact_time: {tx_ms_str}"))?,
        );
        let is_buyer_maker = parse_bool_flag(maker_str)?;
        if price_e8 <= 0 || qty_e8 <= 0 {
            continue;
        }
        out.push(TickRecord {
            ts_engine_ms,
            ts_feed_ms: ts_engine_ms + feed_offset_ms.max(0),
            seq_id,
            price_a_e8: price_e8,
            qty_a_e8: qty_e8,
            price_b_e8: 0,
            qty_b_e8: 0,
            stream_id,
            flags: u8::from(is_buyer_maker),
        });
        count += 1;
    }
    Ok(count)
}

fn read_zip_stream<F>(zip_path: &Path, verify: bool, checksums_ok: &mut usize, mut cb: F) -> Result<(), String>
where
    F: FnMut(BufReader<zip::read::ZipFile<'_, File>>) -> Result<(), String>,
{
    if verify && verify_zip_checksum_if_present(zip_path)? {
        *checksums_ok += 1;
    }
    let file = File::open(zip_path)
        .map_err(|e| format!("failed opening {}: {e}", zip_path.display()))?;
    let mut archive = ZipArchive::new(file)
        .map_err(|e| format!("failed reading zip {}: {e}", zip_path.display()))?;
    if archive.is_empty() {
        return Err(format!("empty zip archive: {}", zip_path.display()));
    }
    let entry = archive
        .by_index(0)
        .map_err(|e| format!("failed opening zip entry in {}: {e}", zip_path.display()))?;
    cb(BufReader::with_capacity(1 << 20, entry))
}

pub fn ingest_to_htick(spec: &IngestSpec, output_path: &Path) -> Result<IngestReport, String> {
    let mut records = Vec::with_capacity(1_000_000);
    let mut target_ser_diffs = Vec::with_capacity(100_000);
    let mut leader_ser_diffs = Vec::with_capacity(100_000);
    let mut target_quotes = 0u64;
    let mut leader_quotes = 0u64;
    let mut checksums_verified = 0usize;

    for p in &spec.target_book_zips {
        read_zip_stream(Path::new(p), spec.verify_checksums, &mut checksums_verified, |r| {
            target_quotes += parse_book_ticker_csv(r, StreamId::TargetQuote, &mut records, &mut target_ser_diffs)?;
            Ok(())
        })?;
    }
    for p in &spec.leader_book_zips {
        read_zip_stream(Path::new(p), spec.verify_checksums, &mut checksums_verified, |r| {
            leader_quotes += parse_book_ticker_csv(r, StreamId::LeaderQuote, &mut records, &mut leader_ser_diffs)?;
            Ok(())
        })?;
    }

    let median_target_feed_ser_ms = if target_ser_diffs.is_empty() {
        spec.default_trade_feed_offset_ms
    } else {
        target_ser_diffs.sort_unstable();
        target_ser_diffs[target_ser_diffs.len() / 2]
    };
    let median_leader_feed_ser_ms = if leader_ser_diffs.is_empty() {
        spec.default_trade_feed_offset_ms
    } else {
        leader_ser_diffs.sort_unstable();
        leader_ser_diffs[leader_ser_diffs.len() / 2]
    };

    let mut target_trades = 0u64;
    for p in &spec.target_trade_zips {
        read_zip_stream(Path::new(p), spec.verify_checksums, &mut checksums_verified, |r| {
            target_trades += parse_agg_trades_csv(r, StreamId::TargetTrade, median_target_feed_ser_ms, &mut records)?;
            Ok(())
        })?;
    }
    let mut leader_trades = 0u64;
    for p in &spec.leader_trade_zips {
        read_zip_stream(Path::new(p), spec.verify_checksums, &mut checksums_verified, |r| {
            leader_trades += parse_agg_trades_csv(r, StreamId::LeaderTrade, median_leader_feed_ser_ms, &mut records)?;
            Ok(())
        })?;
    }
    let mut spot_trades = 0u64;
    for p in &spec.spot_trade_zips {
        read_zip_stream(Path::new(p), spec.verify_checksums, &mut checksums_verified, |r| {
            spot_trades += parse_agg_trades_csv(r, StreamId::SpotTrade, median_leader_feed_ser_ms, &mut records)?;
            Ok(())
        })?;
    }

    if records.is_empty() {
        return Err("no records parsed during ingest".into());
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
        default_trade_feed_offset_ms: median_target_feed_ser_ms,
    };

    if let Some(parent) = output_path.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|e| format!("failed creating parent dir: {e}"))?;
    }
    let file = File::create(output_path)
        .map_err(|e| format!("failed creating {}: {e}", output_path.display()))?;
    let mut writer = BufWriter::with_capacity(1 << 20, file);
    writer
        .write_all(&header.to_le_bytes())
        .map_err(|e| format!("failed writing header: {e}"))?;
    for rec in &records {
        writer
            .write_all(&rec.to_le_bytes())
            .map_err(|e| format!("failed writing record: {e}"))?;
    }
    writer.flush().map_err(|e| format!("failed flushing tape: {e}"))?;

    Ok(IngestReport {
        output_path: output_path.display().to_string(),
        record_count: records.len() as u64,
        target_quotes,
        target_trades,
        leader_quotes,
        leader_trades,
        spot_trades,
        median_target_feed_ser_ms,
        start_ts_ms,
        end_ts_ms,
        checksums_verified,
    })
}

pub fn read_htick_tape(path: &Path) -> Result<(TapeHeader, Vec<TickRecord>), String> {
    let file = File::open(path).map_err(|e| format!("failed opening {}: {e}", path.display()))?;
    let mut reader = BufReader::with_capacity(1 << 20, file);
    let mut hbuf = [0u8; TapeHeader::SIZE];
    reader
        .read_exact(&mut hbuf)
        .map_err(|e| format!("failed reading tape header: {e}"))?;
    let header = TapeHeader::from_le_bytes(&hbuf)?;
    let mut records = Vec::with_capacity(header.record_count as usize);
    let mut rbuf = [0u8; TickRecord::SIZE];
    for _ in 0..header.record_count {
        reader
            .read_exact(&mut rbuf)
            .map_err(|e| format!("truncated .htick tape: {e}"))?;
        records.push(TickRecord::from_le_bytes(&rbuf)?);
    }
    Ok((header, records))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn parses_book_ticker_and_spot_agg_trades() {
        let bt = "update_id,best_bid_price,best_bid_qty,best_ask_price,best_ask_qty,transaction_time,event_time\n\
                  10,64000.1,0.5,64000.2,0.4,1000,1007\n";
        let mut recs = Vec::new();
        let mut diffs = Vec::new();
        let n = parse_book_ticker_csv(Cursor::new(bt), StreamId::TargetQuote, &mut recs, &mut diffs).unwrap();
        assert_eq!(n, 1);
        assert_eq!(diffs, vec![7]);
        assert_eq!(recs[0].ts_engine_ms, 1000);
        assert_eq!(recs[0].ts_feed_ms, 1007);

        let spot = "2935500177,63990.02000000,0.00055000,3509227751,3509227751,1001,False,True\n\
                    2935500178,63990.01000000,0.00108000,3509227752,3509227752,1795305600020286,True,True\n";
        let m = parse_agg_trades_csv(Cursor::new(spot), StreamId::SpotTrade, 6, &mut recs).unwrap();
        assert_eq!(m, 2);
        assert_eq!(recs[1].ts_feed_ms, 1007);
        assert!(!recs[1].is_buyer_maker());
        assert!(recs[2].is_buyer_maker());
        assert_eq!(recs[2].ts_engine_ms, 1_795_305_600_020);
        assert_eq!(normalize_epoch_ms(1_795_305_600_020_286_000), 1_795_305_600_020);
    }
}
