use std::fs::File;
use std::io::{BufRead, BufReader, BufWriter, Write};
use std::path::PathBuf;
use std::time::Instant;

use clap::{Parser, Subcommand};

use hft_core::bybit_ingest::{ingest_bybit_cross_to_htick, BybitIngestSpec};
use hft_core::features::{FeatureEngine, FEATURE_NAMES, NUM_FEATURES};
use hft_core::ingest::{ingest_to_htick, read_htick_tape, IngestSpec};
use hft_core::model::ModelBundle;
use hft_core::risk::RiskConfig;
use hft_core::sim::{run_simulation, SimConfig, SimEngine};
use hft_core::strategy::{AnyStrategy, HawkesHybridConfig, StrategyConfig};
use hft_core::types::{parse_fixed_e8, BookState, FeeSchedule, StreamId, TapeHeader, TickRecord};

#[derive(Parser)]
#[command(name = "hft-cli", about = "Isonade Institutional HFT Replay & Research CLI")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    Ingest {
        #[arg(long)]
        out: PathBuf,
        #[arg(long)]
        tick_size: String,
        #[arg(long)]
        lot_size: String,
        #[arg(long, num_args = 1..)]
        target_book: Vec<String>,
        #[arg(long, num_args = 1..)]
        target_trades: Vec<String>,
        #[arg(long, num_args = 1..)]
        leader_book: Vec<String>,
        #[arg(long, num_args = 1..)]
        leader_trades: Vec<String>,
        #[arg(long, num_args = 0..)]
        spot_trades: Vec<String>,
        #[arg(long)]
        skip_checksums: bool,
        #[arg(long, default_value_t = 6)]
        default_trade_offset_ms: i64,
    },
    IngestBybit {
        #[arg(long)]
        out: PathBuf,
        #[arg(long)]
        tick_size: String,
        #[arg(long)]
        lot_size: String,
        #[arg(long, num_args = 1..)]
        target_ob200: Vec<String>,
        #[arg(long, num_args = 1..)]
        target_trades: Vec<String>,
        #[arg(long, num_args = 1..)]
        leader_trades: Vec<String>,
        #[arg(long, num_args = 0..)]
        spot_trades: Vec<String>,
        #[arg(long)]
        skip_checksums: bool,
        #[arg(long, default_value_t = 6)]
        default_trade_offset_ms: i64,
    },
    DumpDataset {
        #[arg(long)]
        tape: PathBuf,
        #[arg(long)]
        out_bin: PathBuf,
        #[arg(long)]
        out_meta: PathBuf,
        #[arg(long, default_value_t = 5)]
        feed_latency_ms: i64,
        #[arg(long, default_value_t = 5)]
        order_latency_ms: i64,
        #[arg(long, default_value_t = 500)]
        sample_interval_ms: i64,
        #[arg(long, default_value_t = 2_000)]
        max_stale_ms: i64,
        #[arg(long, default_value_t = 1_000)]
        primary_horizon_ms: i64,
    },
    Replay {
        #[arg(long)]
        tape: PathBuf,
        #[arg(long)]
        strategy_json: PathBuf,
        #[arg(long)]
        model_json: Option<PathBuf>,
        #[arg(long, default_value_t = 5)]
        feed_latency_ms: i64,
        #[arg(long, default_value_t = 5)]
        order_latency_ms: i64,
        #[arg(long, default_value_t = 5)]
        cancel_latency_ms: i64,
        #[arg(long, default_value_t = 0.0)]
        maker_bps: f64,
        #[arg(long, default_value_t = 4.0)]
        taker_bps: f64,
        #[arg(long, default_value_t = 0.25)]
        taker_slippage_bps: f64,
        #[arg(long, default_value_t = 0.0)]
        cancel_ahead_ratio: f64,
        #[arg(long, default_value_t = 25_000.0)]
        capital_usd: f64,
        #[arg(long, default_value_t = 15_000.0)]
        max_pos_usd: f64,
        #[arg(long, default_value_t = 5_000.0)]
        max_order_usd: f64,
        #[arg(long, default_value_t = 500.0)]
        max_daily_loss_usd: f64,
        #[arg(long, default_value_t = 40)]
        max_orders_per_sec: usize,
    },
    Bench {
        #[arg(long)]
        tape: PathBuf,
        #[arg(long)]
        strategy_json: PathBuf,
        #[arg(long)]
        model_json: Option<PathBuf>,
    },
    LivePaper {
        #[arg(long, default_value = "0.001")]
        tick_size: String,
        #[arg(long, default_value = "0.01")]
        lot_size: String,
        #[arg(long)]
        strategy_json: Option<PathBuf>,
        #[arg(long)]
        model_json: Option<PathBuf>,
        #[arg(long, default_value_t = 5)]
        feed_latency_ms: i64,
        #[arg(long, default_value_t = 5)]
        order_latency_ms: i64,
        #[arg(long, default_value_t = 5)]
        cancel_latency_ms: i64,
        #[arg(long, default_value_t = 0.0)]
        maker_bps: f64,
        #[arg(long, default_value_t = 4.0)]
        taker_bps: f64,
        #[arg(long, default_value_t = 0.25)]
        taker_slippage_bps: f64,
        #[arg(long, default_value_t = 0.0)]
        cancel_ahead_ratio: f64,
        #[arg(long, default_value_t = 25_000.0)]
        capital_usd: f64,
        #[arg(long, default_value_t = 4_000.0)]
        max_pos_usd: f64,
        #[arg(long, default_value_t = 1_000.0)]
        max_order_usd: f64,
        #[arg(long, default_value_t = 500.0)]
        max_daily_loss_usd: f64,
        #[arg(long, default_value_t = 40)]
        max_orders_per_sec: usize,
        #[arg(long, default_value_t = 1_000)]
        snapshot_interval_ms: i64,
    },
}

fn main() {
    let cli = Cli::parse();
    let res = match cli.command {
        Commands::Ingest {
            out,
            tick_size,
            lot_size,
            target_book,
            target_trades,
            leader_book,
            leader_trades,
            spot_trades,
            skip_checksums,
            default_trade_offset_ms,
        } => run_ingest(
            out,
            tick_size,
            lot_size,
            target_book,
            target_trades,
            leader_book,
            leader_trades,
            spot_trades,
            !skip_checksums,
            default_trade_offset_ms,
        ),
        Commands::IngestBybit {
            out,
            tick_size,
            lot_size,
            target_ob200,
            target_trades,
            leader_trades,
            spot_trades,
            skip_checksums,
            default_trade_offset_ms,
        } => run_ingest_bybit(
            out,
            tick_size,
            lot_size,
            target_ob200,
            target_trades,
            leader_trades,
            spot_trades,
            !skip_checksums,
            default_trade_offset_ms,
        ),
        Commands::DumpDataset {
            tape,
            out_bin,
            out_meta,
            feed_latency_ms,
            order_latency_ms,
            sample_interval_ms,
            max_stale_ms,
            primary_horizon_ms,
        } => run_dump_dataset(
            tape,
            out_bin,
            out_meta,
            feed_latency_ms,
            order_latency_ms,
            sample_interval_ms,
            max_stale_ms,
            primary_horizon_ms,
        ),
        Commands::Replay {
            tape,
            strategy_json,
            model_json,
            feed_latency_ms,
            order_latency_ms,
            cancel_latency_ms,
            maker_bps,
            taker_bps,
            taker_slippage_bps,
            cancel_ahead_ratio,
            capital_usd,
            max_pos_usd,
            max_order_usd,
            max_daily_loss_usd,
            max_orders_per_sec,
        } => run_replay(
            tape,
            strategy_json,
            model_json,
            feed_latency_ms,
            order_latency_ms,
            cancel_latency_ms,
            maker_bps,
            taker_bps,
            taker_slippage_bps,
            cancel_ahead_ratio,
            capital_usd,
            max_pos_usd,
            max_order_usd,
            max_daily_loss_usd,
            max_orders_per_sec,
        ),
        Commands::Bench {
            tape,
            strategy_json,
            model_json,
        } => run_bench(tape, strategy_json, model_json),
        Commands::LivePaper {
            tick_size,
            lot_size,
            strategy_json,
            model_json,
            feed_latency_ms,
            order_latency_ms,
            cancel_latency_ms,
            maker_bps,
            taker_bps,
            taker_slippage_bps,
            cancel_ahead_ratio,
            capital_usd,
            max_pos_usd,
            max_order_usd,
            max_daily_loss_usd,
            max_orders_per_sec,
            snapshot_interval_ms,
        } => run_live_paper(
            tick_size,
            lot_size,
            strategy_json,
            model_json,
            feed_latency_ms,
            order_latency_ms,
            cancel_latency_ms,
            maker_bps,
            taker_bps,
            taker_slippage_bps,
            cancel_ahead_ratio,
            capital_usd,
            max_pos_usd,
            max_order_usd,
            max_daily_loss_usd,
            max_orders_per_sec,
            snapshot_interval_ms,
        ),
    };

    if let Err(err) = res {
        eprintln!("error: {err}");
        std::process::exit(1);
    }
}

#[allow(clippy::too_many_arguments)]
fn run_ingest(
    out: PathBuf,
    tick_size: String,
    lot_size: String,
    target_book: Vec<String>,
    target_trades: Vec<String>,
    leader_book: Vec<String>,
    leader_trades: Vec<String>,
    spot_trades: Vec<String>,
    verify_checksums: bool,
    default_trade_offset_ms: i64,
) -> Result<(), String> {
    let spec = IngestSpec {
        target_book_zips: target_book,
        target_trade_zips: target_trades,
        leader_book_zips: leader_book,
        leader_trade_zips: leader_trades,
        spot_trade_zips: spot_trades,
        tick_size_e8: parse_fixed_e8(&tick_size)?,
        lot_size_e8: parse_fixed_e8(&lot_size)?,
        verify_checksums,
        default_trade_feed_offset_ms: default_trade_offset_ms,
    };
    let report = ingest_to_htick(&spec, &out)?;
    let out_json = serde_json::json!({
        "output_path": report.output_path,
        "record_count": report.record_count,
        "target_quotes": report.target_quotes,
        "target_trades": report.target_trades,
        "leader_quotes": report.leader_quotes,
        "leader_trades": report.leader_trades,
        "spot_trades": report.spot_trades,
        "median_target_feed_ser_ms": report.median_target_feed_ser_ms,
        "start_ts_ms": report.start_ts_ms,
        "end_ts_ms": report.end_ts_ms,
        "checksums_verified": report.checksums_verified,
    });
    println!("{}", serde_json::to_string_pretty(&out_json).unwrap());
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn run_ingest_bybit(
    out: PathBuf,
    tick_size: String,
    lot_size: String,
    target_ob200: Vec<String>,
    target_trades: Vec<String>,
    leader_trades: Vec<String>,
    spot_trades: Vec<String>,
    verify_checksums: bool,
    default_trade_offset_ms: i64,
) -> Result<(), String> {
    let spec = BybitIngestSpec {
        target_ob200_zips: target_ob200,
        target_trade_gzs: target_trades,
        leader_trade_zips: leader_trades,
        spot_trade_zips: spot_trades,
        tick_size_e8: parse_fixed_e8(&tick_size)?,
        lot_size_e8: parse_fixed_e8(&lot_size)?,
        verify_checksums,
        default_trade_feed_offset_ms: default_trade_offset_ms,
    };
    let report = ingest_bybit_cross_to_htick(&spec, &out)?;
    let out_json = serde_json::json!({
        "output_path": report.output_path,
        "record_count": report.record_count,
        "target_quotes": report.target_quotes,
        "target_trades": report.target_trades,
        "leader_quotes": report.leader_quotes,
        "leader_trades": report.leader_trades,
        "spot_trades": report.spot_trades,
        "median_target_feed_ser_ms": report.median_target_feed_ser_ms,
        "start_ts_ms": report.start_ts_ms,
        "end_ts_ms": report.end_ts_ms,
        "checksums_verified": report.checksums_verified,
    });
    println!("{}", serde_json::to_string_pretty(&out_json).unwrap());
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn run_dump_dataset(
    tape: PathBuf,
    out_bin: PathBuf,
    out_meta: PathBuf,
    feed_latency_ms: i64,
    order_latency_ms: i64,
    sample_interval_ms: i64,
    max_stale_ms: i64,
    primary_horizon_ms: i64,
) -> Result<(), String> {
    let (header, records) = read_htick_tape(&tape)?;
    if records.is_empty() {
        return Err("empty tape".into());
    }

    // Build timeline of TargetQuote exchange mids for exact forward target lookup
    let mut target_mids: Vec<(i64, f64, f64, f64)> = Vec::with_capacity(records.len() / 4);
    for r in &records {
        if r.stream_id == StreamId::TargetQuote {
            let b = BookState {
                bid_e8: r.price_a_e8,
                bid_qty_e8: r.qty_a_e8,
                ask_e8: r.price_b_e8,
                ask_qty_e8: r.qty_b_e8,
                ts_engine_ms: r.ts_engine_ms,
                ts_feed_ms: r.ts_feed_ms,
                update_id: r.seq_id,
            };
            if b.is_valid() {
                target_mids.push((
                    r.ts_engine_ms,
                    b.mid_f64(),
                    (b.bid_e8 as f64) / 1e8,
                    (b.ask_e8 as f64) / 1e8,
                ));
            }
        }
    }
    if target_mids.is_empty() {
        return Err("no valid target quotes in tape".into());
    }

    // Sort records by client receipt time (ts_feed_ms + feed_latency_ms) for strict causal feature replay
    let mut feed_order: Vec<(i64, usize)> = records
        .iter()
        .enumerate()
        .map(|(i, r)| (r.ts_feed_ms + feed_latency_ms, i))
        .collect();
    feed_order.sort_unstable();

    let max_h = primary_horizon_ms.max(15_000);
    let end_limit_ms = header.end_ts_ms - order_latency_ms - max_h;
    let start_sample_ms = header.start_ts_ms + 30_000; // 30s warmup

    if let Some(p) = out_bin.parent() {
        std::fs::create_dir_all(p).map_err(|e| e.to_string())?;
    }
    let mut bin_writer = BufWriter::with_capacity(1 << 20, File::create(&out_bin).map_err(|e| e.to_string())?);

    let mut features = FeatureEngine::new();
    let mut f_idx = 0usize;
    let mut mid_cursor = 0usize;
    let mut next_sample_ms = start_sample_ms;
    let mut rows_written = 0u64;

    // Columns per row (f64 LE): NUM_FEATURES features + [ret_250ms, ret_1s, ret_2s, ret_5s, ret_15s, max_abs_move_1s, min_down_2s, max_up_2s, ts_ms]
    const EXTRA_COLS: usize = 9;

    while next_sample_ms <= end_limit_ms {
        while f_idx < feed_order.len() && feed_order[f_idx].0 <= next_sample_ms {
            let rec = &records[feed_order[f_idx].1];
            features.on_event(rec);
            f_idx += 1;
        }
        if features.is_ready(next_sample_ms, max_stale_ms) {
            let entry_ts = next_sample_ms + order_latency_ms;
            while mid_cursor + 1 < target_mids.len() && target_mids[mid_cursor + 1].0 <= entry_ts {
                mid_cursor += 1;
            }
            if target_mids[mid_cursor].0 <= entry_ts {
                let entry_mid = target_mids[mid_cursor].1;
                let mid_250 = lookup_mid_at(&target_mids, mid_cursor, entry_ts + 250);
                let mid_1s = lookup_mid_at(&target_mids, mid_cursor, entry_ts + 1_000);
                let mid_2s = lookup_mid_at(&target_mids, mid_cursor, entry_ts + 2_000);
                let mid_5s = lookup_mid_at(&target_mids, mid_cursor, entry_ts + 5_000);
                let mid_15s = lookup_mid_at(&target_mids, mid_cursor, entry_ts + 15_000);

                // Bidirectional adverse/favorable excursion over [entry_ts, entry_ts + 2000]
                let mut max_abs_move_bps = 0.0_f64;
                let mut min_down_2s_bps = 0.0_f64;
                let mut max_up_2s_bps = 0.0_f64;
                let mut k = mid_cursor;
                while k < target_mids.len() && target_mids[k].0 <= entry_ts + 2_000 {
                    let mv = ((target_mids[k].1 - entry_mid) / entry_mid) * 10_000.0;
                    if target_mids[k].0 <= entry_ts + 1_000 && mv.abs() > max_abs_move_bps {
                        max_abs_move_bps = mv.abs();
                    }
                    if mv < min_down_2s_bps {
                        min_down_2s_bps = mv;
                    }
                    if mv > max_up_2s_bps {
                        max_up_2s_bps = mv;
                    }
                    k += 1;
                }

                let feat = features.extract(next_sample_ms);
                for v in feat {
                    bin_writer.write_all(&v.to_le_bytes()).map_err(|e| e.to_string())?;
                }
                let extras = [
                    ((mid_250 - entry_mid) / entry_mid) * 10_000.0,
                    ((mid_1s - entry_mid) / entry_mid) * 10_000.0,
                    ((mid_2s - entry_mid) / entry_mid) * 10_000.0,
                    ((mid_5s - entry_mid) / entry_mid) * 10_000.0,
                    ((mid_15s - entry_mid) / entry_mid) * 10_000.0,
                    max_abs_move_bps,
                    min_down_2s_bps,
                    max_up_2s_bps,
                    next_sample_ms as f64,
                ];
                for v in extras {
                    bin_writer.write_all(&v.to_le_bytes()).map_err(|e| e.to_string())?;
                }
                rows_written += 1;
            }
        }
        next_sample_ms += sample_interval_ms;
    }
    bin_writer.flush().map_err(|e| e.to_string())?;

    let meta = serde_json::json!({
        "rows": rows_written,
        "cols": NUM_FEATURES + EXTRA_COLS,
        "num_features": NUM_FEATURES,
        "feature_names": FEATURE_NAMES,
        "target_names": [
            "ret_250ms_bps",
            "ret_1s_bps",
            "ret_2s_bps",
            "ret_5s_bps",
            "ret_15s_bps",
            "max_abs_move_1s_bps",
            "min_down_2s_bps",
            "max_up_2s_bps",
            "ts_ms"
        ],
        "feed_latency_ms": feed_latency_ms,
        "order_latency_ms": order_latency_ms,
        "sample_interval_ms": sample_interval_ms,
        "dtype": "float64_le",
    });
    std::fs::write(&out_meta, serde_json::to_string_pretty(&meta).unwrap()).map_err(|e| e.to_string())?;
    println!("{}", serde_json::to_string_pretty(&meta).unwrap());
    Ok(())
}

#[inline]
fn lookup_mid_at(mids: &[(i64, f64, f64, f64)], start_hint: usize, target_ts: i64) -> f64 {
    let slice = &mids[start_hint..];
    let pos = slice.partition_point(|x| x.0 <= target_ts);
    if pos == 0 {
        slice[0].1
    } else {
        slice[pos - 1].1
    }
}

#[allow(clippy::too_many_arguments)]
fn run_replay(
    tape: PathBuf,
    strategy_json: PathBuf,
    model_json: Option<PathBuf>,
    feed_latency_ms: i64,
    order_latency_ms: i64,
    cancel_latency_ms: i64,
    maker_bps: f64,
    taker_bps: f64,
    taker_slippage_bps: f64,
    cancel_ahead_ratio: f64,
    capital_usd: f64,
    max_pos_usd: f64,
    max_order_usd: f64,
    max_daily_loss_usd: f64,
    max_orders_per_sec: usize,
) -> Result<(), String> {
    let (header, records) = read_htick_tape(&tape)?;
    let strat_cfg: StrategyConfig = serde_json::from_str(
        &std::fs::read_to_string(&strategy_json).map_err(|e| e.to_string())?,
    )
    .map_err(|e| e.to_string())?;
    let model = match model_json {
        Some(p) => Some(ModelBundle::load_json(&p)?),
        None => None,
    };

    let sim_cfg = SimConfig {
        feed_latency_ms,
        order_latency_ms,
        cancel_latency_ms,
        taker_slippage_bps,
        cancel_ahead_ratio,
        fees: FeeSchedule {
            maker_bps,
            taker_bps,
        },
    };
    let risk_cfg = RiskConfig {
        initial_capital_usd: capital_usd,
        max_position_notional_usd: max_pos_usd,
        max_order_notional_usd: max_order_usd,
        max_daily_loss_usd,
        max_feed_stale_ms: 2_000,
        max_orders_per_sec,
    };

    let mut strat = AnyStrategy::from_config(strat_cfg, model);
    let summary = run_simulation(&header, &records, &sim_cfg, &risk_cfg, &mut strat);
    println!("{}", serde_json::to_string(&summary).unwrap());
    Ok(())
}

fn run_bench(
    tape: PathBuf,
    strategy_json: PathBuf,
    model_json: Option<PathBuf>,
) -> Result<(), String> {
    let (header, records) = read_htick_tape(&tape)?;
    let strat_cfg: StrategyConfig = serde_json::from_str(
        &std::fs::read_to_string(&strategy_json).map_err(|e| e.to_string())?,
    )
    .map_err(|e| e.to_string())?;
    let model = match model_json {
        Some(p) => Some(ModelBundle::load_json(&p)?),
        None => None,
    };
    let sim_cfg = SimConfig::default();
    let risk_cfg = RiskConfig::default();
    let mut strat = AnyStrategy::from_config(strat_cfg, model);

    let t0 = Instant::now();
    let summary = run_simulation(&header, &records, &sim_cfg, &risk_cfg, &mut strat);
    let wall_ms = t0.elapsed().as_secs_f64() * 1000.0;
    let throughput = (records.len() as f64) / (wall_ms / 1000.0);

    let report = serde_json::json!({
        "total_ticks": records.len(),
        "wall_ms": wall_ms,
        "ticks_per_sec": throughput,
        "avg_strategy_latency_ns": summary.avg_strategy_latency_ns,
        "p99_strategy_latency_ns": summary.p99_strategy_latency_ns,
        "fills_total": summary.fills_total,
    });
    println!("{}", serde_json::to_string_pretty(&report).unwrap());
    Ok(())
}

fn json_fixed_e8(v: &serde_json::Value, key: &str) -> Result<i64, String> {
    match v.get(key) {
        Some(serde_json::Value::String(s)) => parse_fixed_e8(s),
        Some(serde_json::Value::Number(n)) => parse_fixed_e8(&n.to_string()),
        _ => Err(format!("missing or invalid numeric field '{key}'")),
    }
}

fn emit_fills(
    out: &mut BufWriter<std::io::StdoutLock<'_>>,
    engine: &mut SimEngine,
) -> Result<bool, String> {
    let fills = engine.drain_fills();
    let had_fills = !fills.is_empty();
    for fill in fills {
        let msg = serde_json::json!({
            "type": "fill",
            "data": fill,
        });
        writeln!(out, "{msg}").map_err(|e| e.to_string())?;
    }
    Ok(had_fills)
}

fn emit_snapshot(
    out: &mut BufWriter<std::io::StdoutLock<'_>>,
    engine: &SimEngine,
) -> Result<(), String> {
    let msg = serde_json::json!({
        "type": "snapshot",
        "data": engine.snapshot(),
    });
    writeln!(out, "{msg}").map_err(|e| e.to_string())
}

fn flush_live_outputs(
    out: &mut BufWriter<std::io::StdoutLock<'_>>,
    engine: &mut SimEngine,
    now_ms: i64,
    snapshot_interval_ms: i64,
    last_snapshot_ms: &mut i64,
    force_snapshot: bool,
) -> Result<(), String> {
    let had_fills = emit_fills(out, engine)?;
    let due_snap = force_snapshot
        || (snapshot_interval_ms > 0
            && (*last_snapshot_ms == 0 || now_ms - *last_snapshot_ms >= snapshot_interval_ms));
    if due_snap {
        emit_snapshot(out, engine)?;
        *last_snapshot_ms = now_ms;
    }
    if had_fills || due_snap {
        out.flush().map_err(|e| e.to_string())?;
    }
    Ok(())
}

fn parse_live_tick(
    kind: &str,
    v: &serde_json::Value,
    auto_seq: &mut u64,
) -> Result<TickRecord, String> {
    let stream_name = v.get("stream").and_then(|x| x.as_str()).unwrap_or("");
    let stream_id = match (kind, stream_name) {
        ("book", "target") => StreamId::TargetQuote,
        ("book", "leader") => StreamId::LeaderQuote,
        ("trade", "target") => StreamId::TargetTrade,
        ("trade", "leader") => StreamId::LeaderTrade,
        ("trade", "spot") => StreamId::SpotTrade,
        _ => return Err(format!("invalid {kind} stream '{stream_name}'")),
    };
    *auto_seq += 1;
    let ts_engine_ms = v
        .get("ts_engine_ms")
        .and_then(|x| x.as_i64())
        .ok_or_else(|| "missing ts_engine_ms".to_string())?;
    let ts_feed_ms = v
        .get("ts_feed_ms")
        .and_then(|x| x.as_i64())
        .unwrap_or(ts_engine_ms);
    let seq_id = v.get("seq_id").and_then(|x| x.as_u64()).unwrap_or(*auto_seq);

    if kind == "book" {
        return Ok(TickRecord {
            ts_engine_ms,
            ts_feed_ms,
            seq_id,
            price_a_e8: json_fixed_e8(v, "bid")?,
            qty_a_e8: json_fixed_e8(v, "bid_qty")?,
            price_b_e8: json_fixed_e8(v, "ask")?,
            qty_b_e8: json_fixed_e8(v, "ask_qty")?,
            stream_id,
            flags: 0,
        });
    }
    let is_buyer_maker = v
        .get("is_buyer_maker")
        .and_then(|x| x.as_bool())
        .unwrap_or(false);
    Ok(TickRecord {
        ts_engine_ms,
        ts_feed_ms,
        seq_id,
        price_a_e8: json_fixed_e8(v, "price")?,
        qty_a_e8: json_fixed_e8(v, "qty")?,
        price_b_e8: 0,
        qty_b_e8: 0,
        stream_id,
        flags: u8::from(is_buyer_maker),
    })
}

#[allow(clippy::too_many_arguments)]
fn run_live_paper(
    tick_size: String,
    lot_size: String,
    strategy_json: Option<PathBuf>,
    model_json: Option<PathBuf>,
    feed_latency_ms: i64,
    order_latency_ms: i64,
    cancel_latency_ms: i64,
    maker_bps: f64,
    taker_bps: f64,
    taker_slippage_bps: f64,
    cancel_ahead_ratio: f64,
    capital_usd: f64,
    max_pos_usd: f64,
    max_order_usd: f64,
    max_daily_loss_usd: f64,
    max_orders_per_sec: usize,
    snapshot_interval_ms: i64,
) -> Result<(), String> {
    let tick_size_e8 = parse_fixed_e8(&tick_size)?;
    let lot_size_e8 = parse_fixed_e8(&lot_size)?;
    let strat_cfg = match strategy_json {
        Some(p) => serde_json::from_str(&std::fs::read_to_string(&p).map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())?,
        None => StrategyConfig::HawkesHybrid(HawkesHybridConfig::default()),
    };
    let model = match model_json {
        Some(p) => Some(ModelBundle::load_json(&p)?),
        None => None,
    };

    let header = TapeHeader {
        version: 1,
        tick_size_e8,
        lot_size_e8,
        record_count: 0,
        start_ts_ms: 0,
        end_ts_ms: 0,
        default_trade_feed_offset_ms: 0,
    };
    let sim_cfg = SimConfig {
        feed_latency_ms,
        order_latency_ms,
        cancel_latency_ms,
        taker_slippage_bps,
        cancel_ahead_ratio,
        fees: FeeSchedule {
            maker_bps,
            taker_bps,
        },
    };
    let risk_cfg = RiskConfig {
        initial_capital_usd: capital_usd,
        max_position_notional_usd: max_pos_usd,
        max_order_notional_usd: max_order_usd,
        max_daily_loss_usd,
        max_feed_stale_ms: 2_000,
        max_orders_per_sec,
    };

    let mut engine = SimEngine::new(header, sim_cfg, risk_cfg, true);
    let mut strat = AnyStrategy::from_config(strat_cfg, model);

    let stdin = std::io::stdin();
    let stdout = std::io::stdout();
    let mut reader = BufReader::new(stdin.lock());
    let mut writer = BufWriter::new(stdout.lock());
    let mut line = String::with_capacity(512);
    let mut auto_seq = 0u64;
    let mut last_ts_ms = 0i64;
    let mut last_snapshot_ms = 0i64;

    loop {
        line.clear();
        let n = reader.read_line(&mut line).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let v: serde_json::Value = serde_json::from_str(trimmed).map_err(|e| e.to_string())?;
        let kind = v.get("type").and_then(|x| x.as_str()).unwrap_or("");
        match kind {
            "book" | "trade" => {
                let rec = parse_live_tick(kind, &v, &mut auto_seq)?;
                last_ts_ms = last_ts_ms.max(rec.ts_engine_ms);
                engine.step_live_tick(rec, &mut strat);
                flush_live_outputs(
                    &mut writer,
                    &mut engine,
                    last_ts_ms,
                    snapshot_interval_ms,
                    &mut last_snapshot_ms,
                    false,
                )?;
            }
            "clock" => {
                let ts_ms = v
                    .get("ts_ms")
                    .and_then(|x| x.as_i64())
                    .unwrap_or(last_ts_ms);
                last_ts_ms = last_ts_ms.max(ts_ms);
                engine.advance_inclusive(last_ts_ms, &mut strat);
                flush_live_outputs(
                    &mut writer,
                    &mut engine,
                    last_ts_ms,
                    snapshot_interval_ms,
                    &mut last_snapshot_ms,
                    false,
                )?;
            }
            "snapshot" => {
                flush_live_outputs(
                    &mut writer,
                    &mut engine,
                    last_ts_ms,
                    snapshot_interval_ms,
                    &mut last_snapshot_ms,
                    true,
                )?;
            }
            other => return Err(format!("unknown input message type '{other}'")),
        }
    }

    if last_ts_ms > 0 {
        engine.advance_inclusive(last_ts_ms + 5_000, &mut strat);
        emit_fills(&mut writer, &mut engine)?;
    }
    emit_snapshot(&mut writer, &engine)?;
    writer.flush().map_err(|e| e.to_string())?;
    Ok(())
}
