# Isonade Institutional HFT Backtest Report

## Architecture & Methodology
- **Core Engine:** Compiled Rust (`hft_core` + `hft_cli`) discrete-event simulator with fixed-point `1e-8` accounting and exact `i128` P&L/fee math.
- **Data Source:** Real millisecond `bookTicker` + `aggTrades` (USD-M Futures + Spot `aggTrades` lead streams) from `data.binance.vision`, SHA-256 checksum verified.
- **Strategy:** `HawkesHybrid` — Dynamic Cross-Asset Basis Lead-Lag + O(1) Bi-Directional Hawkes Toxicity Shield + Causal ML Meta-Predictor (`Ridge`/`MLP`/`GBDT` + Toxicity Logistic Hazard) + Avellaneda-Stoikov Inventory Skew.
- **Execution Realism:** Separate `feed_latency_ms`, `order_latency_ms`, `cancel_latency_ms`, full cancel-fill race exposure during in-flight cancels, Post-Only (`GTX`) cross rejection, and strictly pessimistic L1 queue-ahead depletion (`cancel_ahead_ratio = 0.0` by default; `aggTrades` only).
- **Split Discipline:** Train `2024-03-24..2024-03-26` -> Validation `2024-03-27` -> **Sealed OOS Test `2024-03-28..2024-03-30`**.

## Engine Compute Benchmark (Core Ultra 9 386H)
- **Throughput:** `556,185` ticks/sec (`13,182,273` ticks in `23701.3 ms`)
- **In-Loop Strategy + ML Inference Latency:** avg `2145 ns` (`2.15 µs`), p99 `3,119 ns` (`3.12 µs`)

## Pair: SOLUSDC (Leader: SOLUSDT)
- **Selected Causal ML Model:** `mlp` | Val IC: `0.2703` | Val R²: `0.07262` | Toxic Separation: `0.5255`

### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)

| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_mm` | -1481.46 | -1478.18 | 3.28 | 13,699 | 190.2 | -115.16 | 0.000 | 1530.51 | -0.079 | -0.997 | -1.077 | 696 | -0.4401 |
| `ofi_taker` | -1454.80 | -62.60 | 1392.20 | 18,199 | 252.6 | -148.86 | 0.000 | 1463.17 | -0.567 | +0.236 | -4.331 | 0 | -0.4628 |
| `hawkes_hybrid_parametric` | -688.60 | -687.68 | 0.91 | 21,126 | 293.3 | -87.71 | 0.000 | 704.32 | +0.165 | -0.523 | -0.358 | 1,819 | -0.1916 |
| `hawkes_hybrid_ml` | -9.63 | -9.60 | 0.04 | 1,253 | 17.4 | -8.10 | 0.008 | 32.83 | +0.181 | -0.333 | -0.153 | 121 | -0.0084 |
| `hawkes_hybrid_ml_taker` | -9.63 | -9.60 | 0.04 | 1,253 | 17.4 | -8.10 | 0.008 | 32.83 | +0.181 | -0.333 | -0.153 | 121 | -0.0084 |

### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)

| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | +26.36 | 692 | 0 | +0.190 | 20.01 |
| 1 | 2 | +44.69 | 364 | 11 | +0.646 | 38.48 |
| 5 | 10 | -9.63 | 1,253 | 121 | -0.153 | -8.10 |
| 10 | 20 | -13.11 | 1,354 | 187 | -0.320 | -10.05 |
| 25 | 50 | -3.62 | 198 | 77 | +0.192 | -5.38 |
| 50 | 100 | -104.83 | 1,738 | 623 | -0.578 | -79.07 |
| 100 | 200 | -2.24 | 109 | 70 | +0.064 | -5.36 |

### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)

| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `zero_maker_0bp` | `pessimistic_q0` | 0.0 / 4.0 | -9.63 | 0.04 | 1,253 | -8.10 |
| `zero_maker_0bp` | `neutral_q50` | 0.0 / 4.0 | -9.55 | 0.04 | 1,253 | -8.04 |
| `stress_1bp` | `pessimistic_q0` | 1.0 / 4.5 | -127.71 | 118.11 | 1,253 | -94.64 |
| `stress_1bp` | `neutral_q50` | 1.0 / 4.5 | -127.63 | 118.11 | 1,253 | -94.58 |
| `vip0_2bp` | `pessimistic_q0` | 2.0 / 5.5 | -245.79 | 236.19 | 1,253 | -143.33 |
| `vip0_2bp` | `neutral_q50` | 2.0 / 5.5 | -245.71 | 236.19 | 1,253 | -143.28 |

## Pair: ETHUSDC (Leader: ETHUSDT)
- **Selected Causal ML Model:** `mlp` | Val IC: `0.2475` | Val R²: `0.06066` | Toxic Separation: `0.5424`

### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)

| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_mm` | -1667.03 | -1660.89 | 6.14 | 9,218 | 127.9 | -94.43 | 0.000 | 1688.38 | -0.007 | -0.911 | -0.918 | 269 | -0.4904 |
| `ofi_taker` | -1515.02 | -45.73 | 1469.29 | 3,223 | 44.7 | -128.12 | 0.000 | 1515.02 | -0.267 | +0.139 | -4.128 | 0 | -0.5179 |
| `hawkes_hybrid_parametric` | -969.72 | -969.10 | 0.61 | 6,822 | 94.7 | -170.79 | 0.000 | 975.36 | -0.043 | -0.776 | -0.819 | 817 | -0.2661 |
| `hawkes_hybrid_ml` | -109.56 | -109.44 | 0.12 | 891 | 12.4 | -81.44 | 0.000 | 113.72 | -0.027 | -0.743 | -0.770 | 158 | -0.0379 |
| `hawkes_hybrid_ml_taker` | -109.56 | -109.44 | 0.12 | 891 | 12.4 | -81.44 | 0.000 | 113.72 | -0.027 | -0.743 | -0.770 | 158 | -0.0379 |

### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)

| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | -7.85 | 160 | 0 | -0.802 | -13.17 |
| 1 | 2 | -13.74 | 213 | 9 | -0.763 | -20.02 |
| 5 | 10 | -109.56 | 891 | 158 | -0.770 | -81.44 |
| 10 | 20 | -85.16 | 721 | 192 | -0.778 | -73.03 |
| 25 | 50 | +0.01 | 22 | 12 | -0.437 | 0.04 |
| 50 | 100 | -3.46 | 16 | 11 | -1.415 | -9.57 |
| 100 | 200 | -45.43 | 296 | 180 | -0.914 | -53.27 |

### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)

| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `zero_maker_0bp` | `pessimistic_q0` | 0.0 / 4.0 | -109.56 | 0.12 | 891 | -81.44 |
| `zero_maker_0bp` | `neutral_q50` | 0.0 / 4.0 | -159.87 | 0.43 | 1,389 | -98.84 |
| `stress_1bp` | `pessimistic_q0` | 1.0 / 4.5 | -241.57 | 132.12 | 891 | -104.75 |
| `stress_1bp` | `neutral_q50` | 1.0 / 4.5 | -366.74 | 207.29 | 1,389 | -142.58 |
| `vip0_2bp` | `pessimistic_q0` | 2.0 / 5.5 | -373.59 | 264.14 | 891 | -109.13 |
| `vip0_2bp` | `neutral_q50` | 2.0 / 5.5 | -573.66 | 414.22 | 1,389 | -152.51 |

## Pair: BTCUSDC (Leader: BTCUSDT)
- **Selected Causal ML Model:** `mlp` | Val IC: `0.2679` | Val R²: `0.07142` | Toxic Separation: `0.5560`

### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)

| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_mm` | -1405.27 | -1400.37 | 4.90 | 11,313 | 157.0 | -134.76 | 0.000 | 1405.27 | -0.027 | -0.770 | -0.799 | 383 | -0.4052 |
| `ofi_taker` | -1515.80 | -44.55 | 1471.25 | 2,901 | 40.3 | -121.31 | 0.000 | 1515.80 | -0.259 | +0.137 | -4.122 | 0 | -0.5187 |
| `hawkes_hybrid_parametric` | -834.49 | -833.76 | 0.73 | 8,978 | 124.6 | -195.54 | 0.000 | 834.77 | -0.035 | -0.568 | -0.604 | 980 | -0.2256 |
| `hawkes_hybrid_ml` | +6.58 | +6.58 | 0.00 | 69 | 1.0 | 14.02 | 0.505 | 2.09 | +0.137 | -0.056 | +0.082 | 11 | -0.0005 |
| `hawkes_hybrid_ml_taker` | +6.58 | +6.58 | 0.00 | 69 | 1.0 | 14.02 | 0.505 | 2.09 | +0.137 | -0.056 | +0.082 | 11 | -0.0005 |

### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)

| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | +10.82 | 88 | 0 | -0.046 | 17.91 |
| 1 | 2 | +10.55 | 84 | 3 | -0.294 | 19.88 |
| 5 | 10 | +6.58 | 69 | 11 | +0.082 | 14.02 |
| 10 | 20 | -55.36 | 963 | 187 | -0.455 | -49.47 |
| 25 | 50 | -4.86 | 72 | 35 | -0.242 | -19.31 |
| 50 | 100 | -7.40 | 41 | 25 | -0.887 | -24.77 |
| 100 | 200 | -5.62 | 37 | 28 | -1.103 | -17.14 |

### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)

| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `zero_maker_0bp` | `pessimistic_q0` | 0.0 / 4.0 | +6.58 | 0.00 | 69 | 14.02 |
| `zero_maker_0bp` | `neutral_q50` | 0.0 / 4.0 | +6.58 | 0.00 | 69 | 14.02 |
| `stress_1bp` | `pessimistic_q0` | 1.0 / 4.5 | -3.40 | 9.97 | 69 | -8.16 |
| `stress_1bp` | `neutral_q50` | 1.0 / 4.5 | -3.40 | 9.97 | 69 | -8.16 |
| `vip0_2bp` | `pessimistic_q0` | 2.0 / 5.5 | -13.37 | 19.95 | 69 | -28.49 |
| `vip0_2bp` | `neutral_q50` | 2.0 / 5.5 | -13.37 | 19.95 | 69 | -28.49 |
