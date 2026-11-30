# Isonade Institutional HFT Backtest Report

## Architecture & Methodology
- **Core Engine:** Compiled Rust (`hft_core` + `hft_cli`) discrete-event simulator with fixed-point `1e-8` accounting and exact `i128` P&L/fee math.
- **Data Source:** Bybit 200-level L2 order book (`ob200`) + Bybit `trades` led by Binance Futures & Spot `aggTrades`.
- **Strategy:** `HawkesHybrid` — Dynamic Cross-Asset Basis Lead-Lag + O(1) Bi-Directional Hawkes Toxicity Shield + Causal ML Meta-Predictor (`Ridge`/`MLP`/`GBDT` + Toxicity Logistic Hazard) + Avellaneda-Stoikov Inventory Skew.
- **Execution Realism:** Separate `feed_latency_ms`, `order_latency_ms`, `cancel_latency_ms`, full cancel-fill race exposure during in-flight cancels, Post-Only (`GTX`) cross rejection, and strictly pessimistic L1 queue-ahead depletion (`cancel_ahead_ratio = 0.0` by default; `aggTrades` only).
- **Split Discipline:** Train `2026-11-22..2026-11-24` -> Validation `2026-11-25` -> **Sealed OOS Test `2026-11-26..2026-11-28`**.

## Engine Compute Benchmark (Core Ultra 9 386H)
- **Throughput:** `389,013` ticks/sec (`1,251,200` ticks in `3216.3 ms`)
- **In-Loop Strategy + ML Inference Latency:** avg `2498 ns` (`2.50 µs`), p99 `3,153 ns` (`3.15 µs`)

## Pair: SOLUSDT (Leader: SOLUSDT)
- **Selected Causal ML Model:** `mlp` | Val IC: `0.2978` | Val R²: `0.08375` | Toxic Separation: `0.5317`

### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)

| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_mm` | -1504.05 | -1500.23 | 3.82 | 12,807 | 177.8 | -198.02 | 0.000 | 1504.05 | +0.824 | -1.996 | -1.175 | 9 | -0.4222 |
| `ofi_taker` | -1502.32 | -228.22 | 1274.11 | 2,410 | 33.4 | -107.83 | 0.000 | 1502.32 | -0.952 | -0.083 | -6.535 | 0 | -0.5335 |
| `hawkes_hybrid_parametric` | -519.54 | -518.76 | 0.78 | 4,457 | 61.9 | -85.20 | 0.000 | 519.54 | +0.788 | -2.123 | -1.335 | 496 | -0.1496 |
| `hawkes_hybrid_ml` | +2.69 | +2.75 | 0.06 | 59 | 0.8 | 6.38 | 0.096 | 4.11 | +0.892 | -1.872 | -0.980 | 5 | -0.0013 |
| `hawkes_hybrid_ml_taker` | +2.69 | +2.75 | 0.06 | 59 | 0.8 | 6.38 | 0.096 | 4.11 | +0.892 | -1.872 | -0.980 | 5 | -0.0013 |

### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)

| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | -6.88 | 56 | 0 | -1.589 | -13.12 |
| 1 | 2 | -4.09 | 57 | 2 | -0.831 | -9.10 |
| 5 | 10 | +2.69 | 59 | 5 | -0.980 | 6.38 |
| 10 | 20 | +4.01 | 56 | 11 | +0.165 | 12.41 |
| 25 | 50 | -8.53 | 76 | 34 | -0.934 | -10.49 |
| 50 | 100 | -88.06 | 788 | 425 | -1.296 | -75.67 |
| 100 | 200 | -6.87 | 57 | 36 | -1.857 | -17.57 |

### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)

| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `zero_maker_0bp` | `pessimistic_q0` | 0.0 / 4.0 | +2.70 | 0.04 | 59 | 6.42 |
| `zero_maker_0bp` | `neutral_q50` | 0.0 / 4.0 | +2.70 | 0.04 | 59 | 6.42 |
| `stress_1bp` | `pessimistic_q0` | 1.0 / 4.5 | -17.39 | 3.29 | 27 | -6.29 |
| `stress_1bp` | `neutral_q50` | 1.0 / 4.5 | -17.49 | 3.30 | 28 | -6.33 |
| `vip0_2bp` | `pessimistic_q0` | 2.0 / 5.5 | -7.88 | 4.28 | 20 | -3.09 |
| `vip0_2bp` | `neutral_q50` | 2.0 / 5.5 | -7.88 | 4.28 | 20 | -3.09 |

## Pair: ETHUSDT (Leader: ETHUSDT)
- **Selected Causal ML Model:** `mlp` | Val IC: `0.2650` | Val R²: `0.06612` | Toxic Separation: `0.5625`

### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)

| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_mm` | -1513.85 | -1506.31 | 7.54 | 12,038 | 167.1 | -104.03 | 0.000 | 1547.56 | +0.241 | -1.090 | -0.852 | 66 | -0.4925 |
| `ofi_taker` | -1503.24 | -81.65 | 1421.59 | 2,100 | 29.1 | -88.27 | 0.000 | 1503.24 | -0.280 | -0.026 | -5.806 | 0 | -0.5496 |
| `hawkes_hybrid_parametric` | -1497.56 | -1496.24 | 1.32 | 11,505 | 159.7 | -205.29 | 0.000 | 1497.56 | +0.103 | -1.033 | -0.931 | 1,641 | -0.4114 |
| `hawkes_hybrid_ml` | -84.29 | -84.21 | 0.08 | 369 | 5.1 | -24.48 | 0.000 | 90.12 | +0.702 | -2.178 | -1.475 | 77 | -0.0353 |
| `hawkes_hybrid_ml_taker` | -84.29 | -84.21 | 0.08 | 369 | 5.1 | -24.48 | 0.000 | 90.12 | +0.702 | -2.178 | -1.475 | 77 | -0.0353 |

### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)

| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | -151.43 | 600 | 0 | -1.362 | -38.26 |
| 1 | 2 | -111.56 | 290 | 19 | -1.771 | -30.53 |
| 5 | 10 | -84.29 | 369 | 77 | -1.475 | -24.48 |
| 10 | 20 | -142.57 | 369 | 120 | -1.843 | -42.01 |
| 25 | 50 | -108.06 | 667 | 341 | -1.029 | -28.70 |
| 50 | 100 | -112.62 | 325 | 246 | -1.378 | -37.74 |
| 100 | 200 | -60.53 | 322 | 294 | -1.295 | -23.88 |

### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)

| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `zero_maker_0bp` | `pessimistic_q0` | 0.0 / 4.0 | -84.27 | 0.06 | 369 | -24.47 |
| `zero_maker_0bp` | `neutral_q50` | 0.0 / 4.0 | -84.27 | 0.06 | 369 | -24.47 |
| `stress_1bp` | `pessimistic_q0` | 1.0 / 4.5 | -133.30 | 42.15 | 286 | -35.65 |
| `stress_1bp` | `neutral_q50` | 1.0 / 4.5 | -133.30 | 42.15 | 286 | -35.65 |
| `vip0_2bp` | `pessimistic_q0` | 2.0 / 5.5 | -66.81 | 18.56 | 64 | -23.34 |
| `vip0_2bp` | `neutral_q50` | 2.0 / 5.5 | -66.81 | 18.56 | 64 | -23.34 |
