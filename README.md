# Isonade — Institutional Microstructure & High-Frequency Trading Engine

**Isonade** is a compiled **Rust + Python** cross-market microstructure research, discrete-event replay, and high-frequency shadow-execution engine for **24/7 crypto perpetuals** (`USDC`-margined 0.00% Maker VIP0 pairs on Binance Futures led by `*USDT` perpetuals & Spot `aggTrades`, plus Bybit L2 `ob200` linear perpetuals led by Binance `aggTrades`).

> **24/7 Market & Execution Boundary:** Crypto perpetuals trade continuously (no 9:30 AM market open). Default workflows run offline on SHA-256 verified historical archives (`data.binance.vision`, `quote-saver.bycsi.com`, `public.bybit.com`) or as a **$0 read-only public WebSocket shadow-paper trader** (`make live-shadow` / `make live-paper`), streaming live Binance Futures quotes/trades into compiled Rust `hft_cli live-paper` to simulate orders, fills, inventory, and `$` P&L locally. No exchange API credentials or live order-submission paths are enabled.

## System Architecture

```text
Historical Archives (.zip / .csv.gz)        Live Public WebSockets (24/7, $0 Read-Only)
   │  SHA-256 verified concurrent fetch        │  fstream.binance.com + data-stream.binance.vision
   ▼                                           ▼
Rust Fixed-Point Ingestor (hft_cli)         Live Shadow Bridge (python/isonade/live_shadow.py)
   │  1e-8 integer prices/lots (.htick)        │  Feeds live BBO, Futures & Spot aggTrades into hft_cli
   ▼                                           ▼
Causal Dataset & ML Trainer (train.py)      Compiled Rust Live Paper Engine (hft_core::sim)
   │  Train-only scaler -> Ridge/MLP/GBDT      │  Simulates GTX orders, q0 queue fills, cancel-race & $ P&L
   ▼                                           ▼
Offline Replay & Stress Suite (hft_cli)     Persistent Live State (.research-output/live/*_status.json & *_fills.jsonl)
   ├─ Separate Exchange Clock (ts_engine_ms) vs Client Clock (ts_feed_ms + L_feed)
   ├─ Inbound Order/Cancel Queues (L_order, L_cancel) with Cancel-Fill Race Exposure
   ├─ Post-Only (GTX) Cross Rejection & Strictly Pessimistic L1 Queue-Ahead Depletion
   ├─ Fail-Closed Risk Guard & SHA-256 Hash-Chained Audit Journal
   └─ Markout Attribution (Spread Capture, 500ms/2s/10s Adverse Selection, Fees)
```

## Core Strategy (`HawkesHybridStrategy`)

1. **Cross-Asset Lead-Lag Fair Value (`*USDT` + Spot $\rightarrow$ Target):** Tracks a slow 30-second log-basis between the deeper price-discovery leader (`*USDT` perp + Spot) and the target contract to isolate sub-second fair-value dislocations.
2. **$O(1)$ Bi-Directional Hawkes Toxicity Shield:** Recursive exponential Hawkes buy/sell trade-arrival kernels (`100 ms` and `1 s` decays) detect informed sweep bursts and trigger immediate emergency cancels on the exposed resting side.
3. **Sub-50 µs In-Process ML Predictor:** Loads validated `Ridge`/`MLP`/`GBDT` + toxicity hazard weights into Rust (`~1.7–3.1 µs` p99 in-loop inference) and gates new entries strictly on unbiased model forecasts (`entry_alpha_bps`), never accumulated bias drift.
4. **Inventory-Skewed Queue-Reactive Quoting & Instant Risk-Backoff:** Applies Avellaneda–Stoikov inventory skew, asymmetric adverse-selection widening, 1-tick inside improvement on wide spreads ($\ge 3$ ticks, or $\ge 2$ ticks when unwinding), Post-Only (`GTX`), and immediate zero-delay cancellation whenever an open quote becomes more aggressive than updated fair value.

## Quickstart

```sh
# 1. Build Rust release binary and run all Rust + Python verification tests
make check

# 2. Run 7-day Binance Vision USDC study (2024-03-24..30, latest available bookTicker)
make study

# 3. Run 7-day Last-Week Bybit L2 ob200 + Binance aggTrades study (2026-11-22..28)
make study-last-week

# 4. Run 30s live WebSocket paper smoke check (no keys, $0, writes .research-output/live/)
make live-shadow

# 5. Run 24/7 continuous live paper trading on real Binance Futures streams ($0)
make live-paper
```

## Layout

- `crates/hft_core/`: Fixed-point types, Binance & Bybit L2 `.htick` ingestors, $O(1)$ microstructure features, validated JSON ML inference, fail-closed risk guard, streaming discrete-event simulator (`SimEngine`), and strategies (`HawkesHybrid`, `NaiveMm`, `OfiTaker`).
- `crates/hft_cli/`: Compiled CLI binary (`ingest`, `ingest-bybit`, `dump-dataset`, `replay`, `bench`, `live-paper`).
- `python/isonade/`: Concurrent downloader, causal ML training/export, parallelized walk-forward evaluation & moving-block bootstrap suite, local Ollama auditor, and read-only WebSocket live paper bridge.
- `configs/`: Study definitions (`*_usdc_study.json`) and calibrated strategy presets (`*_hawkes_ml.strategy.json`).
- `tests/python/`: End-to-end Python/Rust integration, causality, and live-paper IPC tests.
