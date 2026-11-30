use hft_core::features::FeatureEngine;
use hft_core::risk::RiskConfig;
use hft_core::sim::{run_simulation, ClientCommand, HftStrategy, SimConfig, SimEngine, StrategyContext};
use hft_core::types::{FeeSchedule, OrderKind, Side, StreamId, TapeHeader, TickRecord, SCALE};

fn make_quote(ts_ex: i64, ts_fd: i64, seq: u64, stream: StreamId, bid: i64, bq: i64, ask: i64, aq: i64) -> TickRecord {
    TickRecord {
        ts_engine_ms: ts_ex,
        ts_feed_ms: ts_fd,
        seq_id: seq,
        price_a_e8: bid,
        qty_a_e8: bq,
        price_b_e8: ask,
        qty_b_e8: aq,
        stream_id: stream,
        flags: 0,
    }
}

fn make_trade(ts_ex: i64, ts_fd: i64, seq: u64, stream: StreamId, px: i64, qty: i64, buyer_maker: bool) -> TickRecord {
    TickRecord {
        ts_engine_ms: ts_ex,
        ts_feed_ms: ts_fd,
        seq_id: seq,
        price_a_e8: px,
        qty_a_e8: qty,
        price_b_e8: 0,
        qty_b_e8: 0,
        stream_id: stream,
        flags: u8::from(buyer_maker),
    }
}

fn test_header(records: &[TickRecord]) -> TapeHeader {
    TapeHeader {
        version: 1,
        tick_size_e8: 10_000_000, // $0.10
        lot_size_e8: 1_000_000,   // 0.01
        record_count: records.len() as u64,
        start_ts_ms: records.first().map(|r| r.ts_engine_ms).unwrap_or(0),
        end_ts_ms: records.last().map(|r| r.ts_engine_ms).unwrap_or(0),
        default_trade_feed_offset_ms: 5,
    }
}

struct ScriptedOnceStrategy {
    submitted: bool,
    cancelled: bool,
    submit_at_ms: i64,
    cancel_at_ms: i64,
    side: Side,
    kind: OrderKind,
    price_e8: i64,
    qty_e8: i64,
}

impl HftStrategy for ScriptedOnceStrategy {
    fn on_tick(
        &mut self,
        now_ms: i64,
        _rec: &TickRecord,
        features: &FeatureEngine,
        ctx: &StrategyContext<'_>,
        out_cmds: &mut Vec<ClientCommand>,
    ) {
        if !self.submitted
            && now_ms >= self.submit_at_ms
            && features.target_book().is_valid()
            && features.leader_book().is_valid()
        {
            self.submitted = true;
            out_cmds.push(ClientCommand::Submit {
                client_order_id: 0,
                side: self.side,
                kind: self.kind,
                price_e8: self.price_e8,
                qty_e8: self.qty_e8,
            });
        }
        if self.cancel_at_ms > 0 && !self.cancelled && now_ms >= self.cancel_at_ms {
            self.cancelled = true;
            if let Some(o) = ctx.client_open_orders.first() {
                out_cmds.push(ClientCommand::Cancel {
                    client_order_id: o.client_order_id,
                });
            }
        }
    }
}

#[test]
fn queue_ahead_blocks_fill_until_real_volume_clears_front() {
    // At t=1000..1005 book is 100.0 (qty 5.0) / 100.5 (qty 5.0)
    // Client joins best bid at 100.0 for 1.0 unit (qty_ahead = 5.0).
    // Trade of 4.0 at 100.0 must NOT fill us; subsequent trade of 2.0 fills 1.0!
    let records = vec![
        make_quote(1000, 1000, 1, StreamId::LeaderQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        make_quote(1000, 1000, 2, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 100 * SCALE + 50_000_000, 5 * SCALE),
        make_trade(1020, 1020, 3, StreamId::TargetTrade, 100 * SCALE, 4 * SCALE, true),
        make_quote(1050, 1050, 4, StreamId::TargetQuote, 100 * SCALE, 1 * SCALE, 100 * SCALE + 50_000_000, 5 * SCALE),
        // Notice at t=1050 qty dropped to 1.0 without full trade; pessimistic cancel_ahead_ratio=0 keeps ahead=1.0
        make_trade(1080, 1080, 5, StreamId::TargetTrade, 100 * SCALE, 2 * SCALE, true),
        // Exit quote at end: bid 100.2, ask 100.5
        make_quote(1200, 1200, 6, StreamId::TargetQuote, 100 * SCALE + 20_000_000, 5 * SCALE, 100 * SCALE + 50_000_000, 5 * SCALE),
    ];
    let hdr = test_header(&records);
    let sim_cfg = SimConfig {
        feed_latency_ms: 0,
        order_latency_ms: 5,
        cancel_latency_ms: 5,
        taker_slippage_bps: 0.0,
        cancel_ahead_ratio: 0.0,
        fees: FeeSchedule { maker_bps: 0.0, taker_bps: 4.0 },
    };
    let risk_cfg = RiskConfig::default();
    let mut strat = ScriptedOnceStrategy {
        submitted: false,
        cancelled: false,
        submit_at_ms: 1000,
        cancel_at_ms: 0,
        side: Side::Buy,
        kind: OrderKind::PostOnlyLimit,
        price_e8: 100 * SCALE,
        qty_e8: SCALE,
    };
    let sum = run_simulation(&hdr, &records, &sim_cfg, &risk_cfg, &mut strat);
    assert_eq!(sum.maker_fills, 1);
    assert_eq!(sum.final_inventory_e8, SCALE);
    // Bought 1 @ 100.0 (0 fee), liquidated 1 @ 100.2 (4 bps taker fee on 100.2 = 0.04008)
    let expected_pnl = 0.2 - 100.2 * 0.0004;
    assert!((sum.net_pnl_usd - expected_pnl).abs() < 1e-4, "got {}", sum.net_pnl_usd);
}

#[test]
fn cancel_fill_race_fills_order_during_cancel_latency() {
    let records = vec![
        make_quote(1000, 1000, 1, StreamId::LeaderQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        make_quote(1000, 1000, 2, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        make_quote(1020, 1020, 3, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        // Adverse trade arrives at 1025 while cancel sent at 1020 arrives at 1030!
        make_trade(1025, 1025, 4, StreamId::TargetTrade, 100 * SCALE + 20_000_000, SCALE, true),
        make_quote(1100, 1100, 5, StreamId::TargetQuote, 99 * SCALE, 5 * SCALE, 100 * SCALE, 5 * SCALE),
    ];
    let hdr = test_header(&records);
    let sim_cfg = SimConfig {
        feed_latency_ms: 0,
        order_latency_ms: 2,
        cancel_latency_ms: 10, // arrives at 1030 > 1025!
        taker_slippage_bps: 0.0,
        cancel_ahead_ratio: 0.0,
        fees: FeeSchedule { maker_bps: 0.0, taker_bps: 4.0 },
    };
    let mut strat = ScriptedOnceStrategy {
        submitted: false,
        cancelled: false,
        submit_at_ms: 1000,
        cancel_at_ms: 1020,
        side: Side::Buy,
        kind: OrderKind::PostOnlyLimit,
        price_e8: 100 * SCALE + 20_000_000, // inside spread -> qty_ahead = 0
        qty_e8: SCALE,
    };
    let sum = run_simulation(&hdr, &records, &sim_cfg, &RiskConfig::default(), &mut strat);
    assert_eq!(sum.maker_fills, 1);
    assert_eq!(sum.cancel_race_fills, 1);
}

#[test]
fn post_only_crossing_spread_is_rejected() {
    let records = vec![
        make_quote(1000, 1000, 1, StreamId::LeaderQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        make_quote(1000, 1000, 2, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        make_quote(1050, 1050, 3, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
    ];
    let hdr = test_header(&records);
    let sim_cfg = SimConfig::default();
    let mut strat = ScriptedOnceStrategy {
        submitted: false,
        cancelled: false,
        submit_at_ms: 1000,
        cancel_at_ms: 0,
        side: Side::Buy,
        kind: OrderKind::PostOnlyLimit,
        price_e8: 101 * SCALE, // crosses best ask!
        qty_e8: SCALE,
    };
    let sum = run_simulation(&hdr, &records, &sim_cfg, &RiskConfig::default(), &mut strat);
    assert_eq!(sum.post_only_rejects, 1);
    assert_eq!(sum.fills_total, 0);
}

#[test]
fn inside_spread_order_does_not_phantom_fill_on_unrelated_quote_update() {
    // Regression test: an inside-spread Buy Limit at 100.2 must NOT fill just because
    // the exchange's own best_bid stays at 100.0 while best_ask updates from 100.5 to 100.6!
    let records = vec![
        make_quote(1000, 1000, 1, StreamId::LeaderQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        make_quote(1000, 1000, 2, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 100 * SCALE + 50_000_000, 5 * SCALE),
        make_quote(1050, 1050, 3, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 100 * SCALE + 60_000_000, 5 * SCALE),
    ];
    let hdr = test_header(&records);
    let sim_cfg = SimConfig {
        feed_latency_ms: 0,
        order_latency_ms: 2,
        cancel_latency_ms: 2,
        ..Default::default()
    };
    let mut strat = ScriptedOnceStrategy {
        submitted: false,
        cancelled: false,
        submit_at_ms: 1000,
        cancel_at_ms: 0,
        side: Side::Buy,
        kind: OrderKind::PostOnlyLimit,
        price_e8: 100 * SCALE + 20_000_000,
        qty_e8: SCALE,
    };
    let sum = run_simulation(&hdr, &records, &sim_cfg, &RiskConfig::default(), &mut strat);
    assert_eq!(sum.fills_total, 0);
}

struct CancelAllRaceStrategy {
    step: u8,
}

impl HftStrategy for CancelAllRaceStrategy {
    fn on_tick(
        &mut self,
        now_ms: i64,
        _rec: &TickRecord,
        features: &FeatureEngine,
        _ctx: &StrategyContext<'_>,
        out_cmds: &mut Vec<ClientCommand>,
    ) {
        if self.step == 0 && features.target_book().is_valid() && features.leader_book().is_valid() {
            self.step = 1;
            out_cmds.push(ClientCommand::Submit {
                client_order_id: 0,
                side: Side::Buy,
                kind: OrderKind::PostOnlyLimit,
                price_e8: 100 * SCALE + 20_000_000,
                qty_e8: SCALE,
            });
        } else if self.step == 1 && now_ms >= 1005 {
            self.step = 2;
            // CancelAll arrives at 1007 BEFORE Submit arrives at 1020!
            out_cmds.push(ClientCommand::CancelAll);
        }
    }
}

#[test]
fn cancel_all_cancels_inflight_submits_before_exchange_arrival() {
    let records = vec![
        make_quote(1000, 1000, 1, StreamId::LeaderQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        make_quote(1000, 1000, 2, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        make_quote(1005, 1005, 3, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        // Trade arrives at 1050 after both Submit (1020) and CancelAll (1007): order must be dead!
        make_trade(1050, 1050, 4, StreamId::TargetTrade, 100 * SCALE, 5 * SCALE, true),
    ];
    let hdr = test_header(&records);
    let sim_cfg = SimConfig {
        feed_latency_ms: 0,
        order_latency_ms: 20,
        cancel_latency_ms: 2,
        ..Default::default()
    };
    let mut strat = CancelAllRaceStrategy { step: 0 };
    let sum = run_simulation(&hdr, &records, &sim_cfg, &RiskConfig::default(), &mut strat);
    assert_eq!(sum.orders_submitted, 1);
    assert_eq!(sum.fills_total, 0);
}

#[test]
fn streaming_live_engine_emits_exact_fills_and_clamps_out_of_order_ticks() {
    let records = vec![
        make_quote(1000, 1000, 1, StreamId::LeaderQuote, 100 * SCALE, 5 * SCALE, 101 * SCALE, 5 * SCALE),
        // Simulated 2ms out-of-order timestamp between WebSocket shards (998 < 1000)
        make_quote(998, 998, 2, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 100 * SCALE + 50_000_000, 5 * SCALE),
        make_trade(1020, 1020, 3, StreamId::TargetTrade, 100 * SCALE, 6 * SCALE, true),
        make_quote(1050, 1050, 4, StreamId::TargetQuote, 100 * SCALE + 40_000_000, 5 * SCALE, 100 * SCALE + 80_000_000, 5 * SCALE),
    ];
    let hdr = test_header(&records);
    let sim_cfg = SimConfig {
        feed_latency_ms: 0,
        order_latency_ms: 5,
        cancel_latency_ms: 5,
        taker_slippage_bps: 0.0,
        cancel_ahead_ratio: 0.0,
        fees: FeeSchedule { maker_bps: 0.0, taker_bps: 4.0 },
    };
    let mut strat = ScriptedOnceStrategy {
        submitted: false,
        cancelled: false,
        submit_at_ms: 1000,
        cancel_at_ms: 0,
        side: Side::Buy,
        kind: OrderKind::PostOnlyLimit,
        price_e8: 100 * SCALE,
        qty_e8: SCALE,
    };
    let mut engine = SimEngine::new(hdr, sim_cfg, RiskConfig::default(), true);
    let mut fills = Vec::new();
    for rec in records {
        engine.step_live_tick(rec, &mut strat);
        fills.extend(engine.drain_fills());
    }
    assert_eq!(fills.len(), 1);
    assert_eq!(fills[0].price_usd, 100.0);
    assert_eq!(fills[0].qty, 1.0);
    assert!(fills[0].is_maker);

    let snap = engine.snapshot();
    assert_eq!(snap.fills_total, 1);
    assert!((snap.position_qty - 1.0).abs() < 1e-9);
    // Bought 1 @ 100.0, marked at exit best bid 100.4 -> +$0.40 unrealized net P&L
    assert!((snap.net_pnl_usd - 0.40).abs() < 1e-6, "got {}", snap.net_pnl_usd);
}
