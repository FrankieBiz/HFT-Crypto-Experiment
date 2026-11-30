# Isonade — Microsecond Cross-Market HFT Engine & Strategy Proofs

**Isonade** is a compiled **Rust + Python** cross-market microstructure research, discrete-event simulation, and 24/7 shadow-paper engine for **crypto perpetuals** (`USDC`-margined Binance Futures pairs led by `*USDT` perpetuals & Spot `aggTrades`, plus Bybit `ob200` linear perpetuals led by Binance `aggTrades`).

> **Execution Boundary:** Crypto perpetuals trade 24/7/365. All workflows run either offline on verified historical market archives or in **`$0` read-only live WebSocket paper mode** (`make live-paper`), streaming live `fstream.binance.com` + `data-stream.binance.vision` feeds into Rust `hft_cli live-paper`. No exchange credentials or live order-submission paths are enabled.

## Verified Proof Summary

See **[proofs/README.md](proofs/README.md)** for full sealed out-of-sample ablations, charts, JSON logs, and compute benchmarks:

- **Engine Speed:** `556k–740k` ticks/sec discrete-event replay; **`1.7–3.1 µs` p99** in-loop strategy + MLP inference on Core Ultra 9 386H.
- **BTCUSDC (`2024-03-28..30` 72h Sealed OOS, `0/4 bps`, `q0`):** `+$10.82` (`0ms` RTT), `+$10.55` (`2ms` RTT), **`+$6.58`** (`10ms` RTT, Sharpe `+14.02`, DSR `0.505`) vs naive market maker `-$1,405.27` and OFI taker `-$1,515.80`.
- **SOLUSDC (`2024-03-28..30` 72h Sealed OOS, `0/4 bps`, `q0`):** **`+$44.69`** (`2ms` RTT, Sharpe `+38.48`), `+$26.36` (`0ms` RTT), decaying to `-$9.63` at `10ms` RTT and `-$104.83` at `100ms` RTT vs naive MM `-$1,481.46`.
- **ETHUSDC & Bybit `ob200` (`2026-11-22..28`):** Negative net P&L under strict `q0` queue & VIP0 fee assumptions (`ETHUSDC` `-$109.56` vs naive MM `-$1,667.03`; Bybit `SOLUSDT` `-$40.28` vs `-$1,504.05`), isolating the exact low-latency (`<= 10ms` RTT) and zero-maker regime boundary.

![SOLUSDC Sealed OOS](proofs/charts/solusdc_oos_charts.png)
![BTCUSDC Sealed OOS](proofs/charts/btcusdc_oos_charts.png)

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
- `models/`: Pre-trained causal `MLP` + toxicity `model.json` weights for turnkey live paper execution.
- `proofs/`: Sealed out-of-sample reports, equity & latency-decay PNG charts, metric JSONs, and sample live telemetry.
- `tests/python/`: End-to-end Python/Rust integration, causality, and live-paper IPC tests.
