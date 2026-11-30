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

fn synthetic_linear_bundle(
    fair_weights: Vec<f64>,
    tox_down_intercept: Option<f64>,
    tox_up_intercept: Option<f64>,
) -> hft_core::model::ModelBundle {
    use hft_core::features::{FEATURE_NAMES, NUM_FEATURES};
    use hft_core::model::{ModelBundle, PredictorModel};
    ModelBundle {
        version: "v4-test".to_string(),
        symbol: "TEST".to_string(),
        train_window: "test".to_string(),
        feature_names: FEATURE_NAMES.iter().map(|s| (*s).to_string()).collect(),
        scaler_mean: vec![0.0; NUM_FEATURES],
        scaler_std: vec![1.0; NUM_FEATURES],
        fair_model: PredictorModel::Linear {
            intercept: 0.0,
            weights: fair_weights,
        },
        toxic_model: None,
        meso_model: None,
        toxic_down_model: tox_down_intercept.map(|intercept| PredictorModel::Linear {
            intercept,
            weights: vec![0.0; NUM_FEATURES],
        }),
        toxic_up_model: tox_up_intercept.map(|intercept| PredictorModel::Linear {
            intercept,
            weights: vec![0.0; NUM_FEATURES],
        }),
        horizon_ms: 1000,
    }
}

#[test]
fn hawkes_unwind_profit_guard_blocks_loss_exit_unless_stop_alpha_triggers() {
    use hft_core::features::NUM_FEATURES;
    use hft_core::strategy::{HawkesHybridConfig, HawkesHybridStrategy};

    // Weight 1.0 on basis_dislocation_bps (feature 0):
    // Leader above Target => positive entry alpha; Leader below Target => negative alpha.
    let mut w = vec![0.0; NUM_FEATURES];
    w[0] = 1.0;
    let bundle = synthetic_linear_bundle(w, None, None);

    let run_with_stop = |stop_alpha_bps: f64, leader_drop_bid: i64, leader_drop_ask: i64| {
        let records = vec![
            // Warmup at t=900 so basis_slow initializes aligned (basis_dislocation_bps = 0, no entry yet)
            make_quote(900, 900, 1, StreamId::LeaderQuote, 100 * SCALE, 5 * SCALE, 100 * SCALE + 20_000_000, 5 * SCALE),
            make_quote(900, 900, 2, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 100 * SCALE + 20_000_000, 5 * SCALE),
            // Entry window: Leader leads +3 bps -> opens Long #1 @ 100.00
            make_quote(1000, 1000, 3, StreamId::LeaderQuote, 100 * SCALE + 3_000_000, 5 * SCALE, 100 * SCALE + 23_000_000, 5 * SCALE),
            make_quote(1000, 1000, 4, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 100 * SCALE + 20_000_000, 5 * SCALE),
            // Leader normalizes at t=1015 (before min_quote_life_ms/2 = 25ms) so Long #1 fills once and no Long #2 opens
            make_quote(1015, 1015, 5, StreamId::LeaderQuote, 100 * SCALE, 5 * SCALE, 100 * SCALE + 20_000_000, 5 * SCALE),
            make_trade(1020, 1020, 6, StreamId::TargetTrade, 100 * SCALE, 20 * SCALE, true),
            // Price drops below entry; Ask at 99.90 would realize a loss relative to 100.00 entry.
            make_quote(1040, 1040, 7, StreamId::LeaderQuote, leader_drop_bid, 5 * SCALE, leader_drop_ask, 5 * SCALE),
            make_quote(1041, 1041, 8, StreamId::TargetQuote, 99 * SCALE + 80_000_000, 5 * SCALE, 99 * SCALE + 90_000_000, 5 * SCALE),
            // After min_quote_life_ms (50ms from 1020) expires, 1075 cancels the old Ask and 1085 places the new Ask.
            make_quote(1075, 1075, 9, StreamId::TargetQuote, 99 * SCALE + 80_000_000, 5 * SCALE, 99 * SCALE + 90_000_000, 5 * SCALE),
            make_quote(1085, 1085, 10, StreamId::TargetQuote, 99 * SCALE + 80_000_000, 5 * SCALE, 99 * SCALE + 90_000_000, 5 * SCALE),
            // Aggressive buyer lifts up to 100.00 (still below 100.10 profit guard, at/above 99.90 stop unwind)
            make_trade(1100, 1100, 11, StreamId::TargetTrade, 100 * SCALE, 25 * SCALE, false),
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
        let cfg = HawkesHybridConfig {
            order_notional_usd: 1000.0,
            max_pos_notional_usd: 5000.0,
            min_half_spread_bps: 10.0,
            spread_capture_mult: 0.0,
            vol_spread_mult: 0.0,
            gamma_bps: 25.0,
            toxic_cancel_bps: 100.0,
            hawkes_toxic_thresh: 10.0,
            min_improve_spread_ticks: 10,
            reprice_deadband_ticks: 0,
            min_quote_life_ms: 50,
            decision_interval_ms: 1,
            fair_alpha_scale: 1.0,
            entry_alpha_bps: 1.0,
            unwind_min_edge_bps: 5.0,
            unwind_stop_alpha_bps: stop_alpha_bps,
            qi_confirm_min: -1.0,
            ..HawkesHybridConfig::default()
        };
        let mut strat = HawkesHybridStrategy::new(cfg, Some(bundle.clone()));
        let mut engine = SimEngine::new(hdr, sim_cfg, RiskConfig::default(), true);
        let mut fills = Vec::new();
        for rec in records {
            engine.step_live_tick(rec, &mut strat);
            fills.extend(engine.drain_fills());
        }
        let sum = engine.finalize(&mut strat);
        (sum, fills)
    };

    // Mild dip (basis ~ 0) with high stop threshold -> profit guard holds Ask >= 100.10, blocks loss fill during tape
    // (position closes only via terminal markout at tape end -> 1 maker entry + 1 terminal taker).
    let (guarded, g_fills) = run_with_stop(50.0, 99 * SCALE + 80_000_000, 99 * SCALE + 90_000_000);
    assert_eq!(guarded.maker_fills, 1, "profit guard should block maker unwind below entry+edge; fills={:?}", g_fills);
    assert_eq!(guarded.taker_fills, 1, "unclosed inventory flattens at end of tape; fills={:?}", g_fills);
    assert!(guarded.final_inventory_e8 > 0, "inventory must remain open until end under profit guard");

    // Mild bearish signal (-3 bps <= -2.0 stop threshold) -> stop bypass allows maker unwind @ 99.90.
    let (stopped, s_fills) = run_with_stop(2.0, 99 * SCALE + 77_000_000, 99 * SCALE + 87_000_000);
    assert_eq!(stopped.maker_fills, 2, "stop-alpha reversal should allow urgent maker unwind fill; fills={:?}", s_fills);
    assert_eq!(s_fills[1].side, Side::Sell);
    assert!(s_fills[1].price_usd < 100.0, "stop unwind should fill below entry when stop alpha flips, got {}", s_fills[1].price_usd);
    assert!(stopped.final_inventory_e8.abs() < SCALE, "inventory should be nearly flat after stop unwind, got {}", stopped.final_inventory_e8);
}

#[test]
fn hawkes_bidirectional_toxicity_down_model_pulls_bids_keeps_asks() {
    use hft_core::features::NUM_FEATURES;
    use hft_core::strategy::{HawkesHybridConfig, HawkesHybridStrategy};

    // High tox_down (~0.982 > 0.55) pulls Bid while low tox_up (~0.018 <= 0.55) keeps Ask quoting.
    let bundle = synthetic_linear_bundle(vec![0.0; NUM_FEATURES], Some(4.0), Some(-4.0));
    let records = vec![
        make_quote(1000, 1000, 1, StreamId::LeaderQuote, 100 * SCALE, 5 * SCALE, 100 * SCALE + 20_000_000, 5 * SCALE),
        make_quote(1000, 1000, 2, StreamId::TargetQuote, 100 * SCALE, 5 * SCALE, 100 * SCALE + 20_000_000, 5 * SCALE),
        // Sell sweeps bid at 100.00 -> Bid should NOT have been posted
        make_trade(1020, 1020, 3, StreamId::TargetTrade, 100 * SCALE, 20 * SCALE, true),
        // Buy lifts ask at 100.20 -> Ask SHOULD still be active and fill
        make_trade(1030, 1030, 4, StreamId::TargetTrade, 100 * SCALE + 20_000_000, 20 * SCALE, false),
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
    let cfg = HawkesHybridConfig {
        order_notional_usd: 1000.0,
        max_pos_notional_usd: 5000.0,
        min_half_spread_bps: 1.0,
        spread_capture_mult: 0.5,
        vol_spread_mult: 0.0,
        toxic_cancel_bps: 50.0,
        hawkes_toxic_thresh: 10.0,
        max_toxic_prob: 0.55,
        min_improve_spread_ticks: 10,
        reprice_deadband_ticks: 0,
        min_quote_life_ms: 1,
        decision_interval_ms: 1,
        entry_alpha_bps: 0.0,
        qi_confirm_min: -1.0,
        ..HawkesHybridConfig::default()
    };
    let mut strat = HawkesHybridStrategy::new(cfg, Some(bundle));
    let mut engine = SimEngine::new(hdr, sim_cfg, RiskConfig::default(), true);
    let mut fills = Vec::new();
    for rec in records {
        engine.step_live_tick(rec, &mut strat);
        fills.extend(engine.drain_fills());
    }
    let snap = engine.snapshot();
    assert_eq!(fills.len(), 1, "only Ask fill should occur under tox_down emergency pull, got {:?}", fills);
    assert_eq!(fills[0].side, Side::Sell, "Ask should remain quoting when only tox_down is high");
    assert!(snap.position_qty < -9.0, "Ask fill should result in short inventory, got {}", snap.position_qty);
}
