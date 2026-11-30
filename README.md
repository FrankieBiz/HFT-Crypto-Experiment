# Isonade — Microsecond Cross-Market HFT Engine & V4 Strategy Proofs

**Isonade** is a compiled **Rust + Python** cross-market microstructure research, discrete-event simulation, and 24/7 shadow-paper engine for **crypto perpetuals** (`USDC`-margined Binance Futures pairs led by `*USDT` perpetuals & Spot `aggTrades`, plus Bybit `ob200` linear perpetuals led by Binance `aggTrades`).

> **Execution Boundary:** Crypto perpetuals trade 24/7/365. All workflows run either offline on verified historical market archives or in **`$0` read-only live WebSocket paper mode** (`make live-paper`), streaming live `fstream.binance.com` + `data-stream.binance.vision` feeds into Rust `hft_cli live-paper`. No exchange credentials or live order-submission paths are enabled.

## V4 Proof Summary

See **[proofs/README.md](proofs/README.md)** for full sealed out-of-sample ablations, charts, JSON logs, and compute benchmarks (comparing V3 -> V4 across all 5 pairs):

- **Engine Speed:** `389k–457k` ticks/sec discrete-event replay across 28 features; **`2.13–2.50 µs` avg / `2.86–3.15 µs` p99** in-loop strategy + multi-head ML inference on Core Ultra 9 386H.
- **`ETHUSDC` V4 (`2024-03-28..30` 72h Sealed OOS, `q0` queue, `10ms` RTT):** **`+$32.95`** (V3 `-$109.56`), **Sharpe `+17.59`** (`DSR 0.452`), **Max DD `$7.03`**, **`+0.323 bps` 2s net markout** — and stays positive even under **`VIP0 2.0/5.5 bps` fees (`+$12.99`, Sharpe `5.11`)** and sparse `200ms` RTT (`+$1.73`), vs naive MM `-$1,592.61` and OFI taker `-$1,515.02`.
- **`SOLUSDC` V4 (`2024-03-28..30` 72h Sealed OOS, `q0` queue, `0/4 bps`):** **`+$106.05`** (`0ms` RTT, Sharpe `23.16`), `+$67.68` (`2ms` RTT, Sharpe `14.81`), **`+$15.43`** (`10ms` RTT, V3 `-$9.63`, Sharpe `+3.63`) vs naive MM `-$1,481.46`.
- **`BTCUSDC` V4 (`2024-03-28..30` 72h Sealed OOS, `q0` queue, `0/4 bps`):** **`+$13.40`** (`10ms` RTT, 2x V3 `+$6.58`, Sharpe `+9.18`), remaining positive through `100ms` RTT (`+$13.20`) and `1.0/4.5 bps` stress (`+$0.29`), negative at `200ms` (`-$6.47`) & `VIP0 2.0/5.5` (`-$7.70`).
- **Recent Bybit `ob200` (`2026-11-26..28` 72h Sealed OOS, `q0` queue, `0/4 bps`):** `SOLUSDT` turns positive (**`+$2.69`** at `10ms` RTT, Sharpe `+6.38`; `+$4.01` at `20ms` RTT) vs V3 `-$40.28`; `ETHUSDT` cuts losses by 79% (`-$405.88` → `-$84.29`) but remains negative OOS.

![ETHUSDC V4 Sealed OOS](proofs/charts/ethusdc_oos_charts.png)
![SOLUSDC V4 Sealed OOS](proofs/charts/solusdc_oos_charts.png)

## System Architecture

```text
Historical Archives (.zip / .csv.gz)        Live Public WebSockets (24/7, $0 Read-Only)
   │  SHA-256 verified concurrent fetch        │  fstream.binance.com + data-stream.binance.vision
   ▼                                           ▼
Rust Fixed-Point Ingestor (hft_cli)         Live Shadow Bridge (python/isonade/live_shadow.py)
   │  1e-8 integer prices/lots (.htick)        │  Feeds live BBO, Futures & Spot aggTrades into hft_cli
   ▼                                           ▼
Multi-Horizon ML Trainer (train.py)         Compiled Rust Live Paper Engine (hft_core::sim)
   │  28 feats -> 1s MLP + 5s Ridge + Tox±     │  Simulates GTX orders, q0 queue fills, cancel-race & $ P&L
   ▼                                           ▼
Offline Replay & Stress Suite (hft_cli)     Persistent Live State (.research-output/live/*_status.json & *_fills.jsonl)
   ├─ Separate Exchange Clock (ts_engine_ms) vs Client Clock (ts_feed_ms + L_feed)
   ├─ Inbound Order/Cancel Queues (L_order, L_cancel) with Cancel-Fill Race Exposure
   ├─ Post-Only (GTX) Cross Rejection & Strictly Pessimistic L1 Queue-Ahead Depletion
   ├─ Entry-Cost Unwind Profit Guard (avg_entry_price_e8) & Fee-Aware Half-Spread Floor
   └─ Fail-Closed Risk Guard, SHA-256 Audit Journal & Markout Attribution
```

## Core Strategy (`HawkesHybridStrategy` V4)

1. **Cross-Asset Multi-Horizon Alpha (`*USDT` + Spot → Target):** 28 causal features tracking slow 30s basis dislocations, basis velocity, `100ms`/`1s`/`10s` OFI & return lags, L1 queue imbalance, signed 5s volume flow, and short/slow realized volatility burst ratios, combining `1s` MLP + `5s` Ridge predictions (`meso_weight`).
2. **Bi-Directional $O(1)$ Hawkes & ML Toxicity Shield:** Recursive Hawkes flow kernels plus separate downside (`toxic_down_model`) and upside (`toxic_up_model`) logistic hazard classifiers independently pull only the exposed Bid or Ask resting quote on informed flow spikes.
3. **Entry-Cost Profit Guard & Stop-Alpha Reversal:** `ClientTracker` propagates exact filled `avg_entry_price_e8` and `pos_age_ms` so unwind quotes do not scratch at a loss (`unwind_min_edge_bps + 2 * maker_fee_bps`) unless inventory approaches limits, `max_hold_ms` expires, or unbiased alpha reverses past `-unwind_stop_alpha_bps`.
4. **Queue-Reactive Asymmetric Quoting & Instant Risk-Backoff:** Applies L1 queue confirmation (`qi_confirm_min`), Avellaneda–Stoikov inventory skew, bidirectional adverse-selection cushions, Post-Only (`GTX`), and zero-delay cancel-on-backoff.

## Quickstart

```sh
# 1. Build Rust release binary and run all Rust + Python verification tests
make check

# 2. Run 7-day Binance Vision USDC study (2024-03-24..30, latest available bookTicker)
make study

# 3. Run 7-day Last-Week Bybit L2 ob200 + Binance aggTrades study (2026-11-22..28)
make study-last-week

# 4. Run 30s live WebSocket paper smoke check (defaults to TARGET=ethusdc, no keys, $0)
make live-shadow

# 5. Run 24/7 continuous live paper trading on real Binance Futures + Spot streams ($0)
make live-paper              # defaults to ETHUSDC V4
make live-paper TARGET=solusdc  # or BTCUSDC / SOLUSDC

# 6. Start the live read-only web dashboard (http://127.0.0.1:8787)
make live-dashboard
```

## Layout

- `crates/hft_core/`: Fixed-point types, Binance & Bybit L2 `.htick` ingestors, 28-feature $O(1)$ microstructure engine, multi-head JSON ML inference, fail-closed risk guard, streaming discrete-event simulator (`SimEngine`), and strategies (`HawkesHybrid`, `NaiveMm`, `OfiTaker`).
- `crates/hft_cli/`: Compiled CLI binary (`ingest`, `ingest-bybit`, `dump-dataset`, `replay`, `bench`, `live-paper`).
- `python/isonade/`: Concurrent downloader, multi-horizon ML training/export, parallelized walk-forward evaluation & moving-block bootstrap suite, local Ollama auditor, and read-only WebSocket live paper bridge.
- `configs/`: Study definitions (`*_usdc_study.json`) and V4 validation-selected strategy presets (`*_hawkes_ml.strategy.json`).
- `models/`: Pre-trained 28-feature `MLP` + `5s` meso `Ridge` + bidirectional toxicity `model.json` weights for turnkey live paper execution.
- `proofs/`: Sealed out-of-sample V4 reports, equity & latency-decay PNG charts, metric JSONs, and sample live telemetry.
- `tests/python/`: End-to-end Python/Rust integration, causality, and live-paper IPC tests.
