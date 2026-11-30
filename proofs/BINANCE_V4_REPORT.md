# Isonade Institutional HFT Backtest Report

## Architecture & Methodology
- **Core Engine:** Compiled Rust (`hft_core` + `hft_cli`) discrete-event simulator with fixed-point `1e-8` accounting and exact `i128` P&L/fee math.
- **Data Source:** Real millisecond `bookTicker` + `aggTrades` (USD-M Futures + Spot `aggTrades` lead streams) from `data.binance.vision`, SHA-256 checksum verified.
- **Strategy:** `HawkesHybrid` — Dynamic Cross-Asset Basis Lead-Lag + O(1) Bi-Directional Hawkes Toxicity Shield + Causal ML Meta-Predictor (`Ridge`/`MLP`/`GBDT` + Toxicity Logistic Hazard) + Avellaneda-Stoikov Inventory Skew.
- **Execution Realism:** Separate `feed_latency_ms`, `order_latency_ms`, `cancel_latency_ms`, full cancel-fill race exposure during in-flight cancels, Post-Only (`GTX`) cross rejection, and strictly pessimistic L1 queue-ahead depletion (`cancel_ahead_ratio = 0.0` by default; `aggTrades` only).
- **Split Discipline:** Train `2024-03-24..2024-03-26` -> Validation `2024-03-27` -> **Sealed OOS Test `2024-03-28..2024-03-30`**.

## Engine Compute Benchmark (Core Ultra 9 386H)
- **Throughput:** `456,831` ticks/sec (`9,877,424` ticks in `21621.6 ms`)
- **In-Loop Strategy + ML Inference Latency:** avg `2128 ns` (`2.13 µs`), p99 `2,861 ns` (`2.86 µs`)

## Pair: SOLUSDC (Leader: SOLUSDT)
- **Selected Causal ML Model:** `mlp` | Val IC: `0.2710` | Val R²: `0.07295` | Toxic Separation: `0.5278`

### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)

| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_mm` | -1481.46 | -1478.18 | 3.28 | 13,699 | 190.2 | -115.16 | 0.000 | 1530.51 | -0.079 | -0.997 | -1.077 | 696 | -0.4401 |
| `ofi_taker` | -1452.40 | -60.20 | 1392.20 | 18,199 | 252.6 | -145.60 | 0.000 | 1464.13 | -0.567 | +0.236 | -4.330 | 0 | -0.4621 |
| `hawkes_hybrid_parametric` | -688.60 | -687.68 | 0.91 | 21,126 | 293.3 | -87.71 | 0.000 | 704.32 | +0.165 | -0.523 | -0.358 | 1,819 | -0.1916 |
| `hawkes_hybrid_ml` | +15.43 | +15.59 | 0.16 | 5,376 | 74.6 | 3.63 | 0.061 | 33.32 | +0.227 | -0.333 | -0.106 | 479 | -0.0128 |
| `hawkes_hybrid_ml_taker` | +15.43 | +15.59 | 0.16 | 5,376 | 74.6 | 3.63 | 0.061 | 33.32 | +0.227 | -0.333 | -0.106 | 479 | -0.0128 |

### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)

| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | +106.05 | 5,223 | 0 | +0.048 | 23.16 |
| 1 | 2 | +67.68 | 5,005 | 156 | +0.029 | 14.81 |
| 5 | 10 | +15.43 | 5,376 | 479 | -0.106 | 3.63 |
| 10 | 20 | -81.23 | 5,059 | 672 | -0.217 | -18.76 |
| 25 | 50 | -51.91 | 4,584 | 1,191 | -0.359 | -13.47 |
| 50 | 100 | -125.54 | 4,741 | 1,877 | -0.515 | -32.93 |
| 100 | 200 | -168.72 | 3,897 | 1,973 | -0.594 | -55.04 |

### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)

| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `zero_maker_0bp` | `pessimistic_q0` | 0.0 / 4.0 | +15.43 | 0.16 | 5,376 | 3.63 |
| `zero_maker_0bp` | `neutral_q50` | 0.0 / 4.0 | -10.37 | 0.10 | 5,180 | -2.51 |
| `stress_1bp` | `pessimistic_q0` | 1.0 / 4.5 | -174.37 | 192.70 | 2,068 | -45.27 |
| `stress_1bp` | `neutral_q50` | 1.0 / 4.5 | -174.37 | 192.70 | 2,068 | -45.27 |
| `vip0_2bp` | `pessimistic_q0` | 2.0 / 5.5 | -11.42 | 97.63 | 515 | -2.98 |
| `vip0_2bp` | `neutral_q50` | 2.0 / 5.5 | -11.42 | 97.63 | 515 | -2.98 |

## Pair: ETHUSDC (Leader: ETHUSDT)
- **Selected Causal ML Model:** `mlp` | Val IC: `0.2488` | Val R²: `0.06045` | Toxic Separation: `0.5518`

### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)

| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_mm` | -1592.61 | -1586.51 | 6.11 | 9,219 | 128.0 | -114.87 | 0.000 | 1611.83 | -0.007 | -0.911 | -0.920 | 269 | -0.4666 |
| `ofi_taker` | -1515.02 | -45.73 | 1469.29 | 3,223 | 44.7 | -128.12 | 0.000 | 1515.02 | -0.267 | +0.139 | -4.128 | 0 | -0.5179 |
| `hawkes_hybrid_parametric` | -969.72 | -969.10 | 0.61 | 6,822 | 94.7 | -170.79 | 0.000 | 975.36 | -0.043 | -0.776 | -0.819 | 817 | -0.2661 |
| `hawkes_hybrid_ml` | +32.95 | +33.02 | 0.07 | 92 | 1.3 | 17.59 | 0.452 | 7.03 | +0.693 | -0.370 | +0.323 | 20 | +0.0006 |
| `hawkes_hybrid_ml_taker` | +32.95 | +33.02 | 0.07 | 92 | 1.3 | 17.59 | 0.452 | 7.03 | +0.693 | -0.370 | +0.323 | 20 | +0.0006 |

### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)

| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | +30.14 | 89 | 0 | +0.354 | 18.62 |
| 1 | 2 | +28.51 | 83 | 5 | +0.526 | 17.70 |
| 5 | 10 | +32.95 | 92 | 20 | +0.323 | 17.59 |
| 10 | 20 | -2.00 | 143 | 45 | -0.871 | -1.05 |
| 25 | 50 | -27.77 | 50 | 29 | -0.365 | -15.25 |
| 50 | 100 | -15.53 | 36 | 25 | -1.064 | -16.83 |
| 100 | 200 | +1.73 | 35 | 27 | -1.561 | 1.39 |

### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)

| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `zero_maker_0bp` | `pessimistic_q0` | 0.0 / 4.0 | +32.95 | 0.07 | 92 | 17.59 |
| `zero_maker_0bp` | `neutral_q50` | 0.0 / 4.0 | +32.95 | 0.07 | 92 | 17.59 |
| `stress_1bp` | `pessimistic_q0` | 1.0 / 4.5 | +22.36 | 13.28 | 92 | 12.24 |
| `stress_1bp` | `neutral_q50` | 1.0 / 4.5 | +22.36 | 13.28 | 92 | 12.24 |
| `vip0_2bp` | `pessimistic_q0` | 2.0 / 5.5 | +12.99 | 10.80 | 37 | 5.11 |
| `vip0_2bp` | `neutral_q50` | 2.0 / 5.5 | +12.99 | 10.80 | 37 | 5.11 |

## Pair: BTCUSDC (Leader: BTCUSDT)
- **Selected Causal ML Model:** `mlp` | Val IC: `0.2653` | Val R²: `0.07012` | Toxic Separation: `0.5672`

### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)

| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_mm` | -1405.27 | -1400.37 | 4.90 | 11,313 | 157.0 | -134.76 | 0.000 | 1405.27 | -0.027 | -0.770 | -0.799 | 383 | -0.4052 |
| `ofi_taker` | -1515.80 | -44.55 | 1471.25 | 2,901 | 40.3 | -121.31 | 0.000 | 1515.80 | -0.259 | +0.137 | -4.122 | 0 | -0.5187 |
| `hawkes_hybrid_parametric` | -834.49 | -833.76 | 0.73 | 8,978 | 124.6 | -195.54 | 0.000 | 834.77 | -0.035 | -0.568 | -0.604 | 980 | -0.2256 |
| `hawkes_hybrid_ml` | +13.40 | +13.83 | 0.43 | 109 | 1.5 | 9.18 | 0.151 | 15.58 | +0.491 | -1.337 | -0.846 | 29 | -0.0031 |
| `hawkes_hybrid_ml_taker` | +13.40 | +13.83 | 0.43 | 109 | 1.5 | 9.18 | 0.151 | 15.58 | +0.491 | -1.337 | -0.846 | 29 | -0.0031 |

### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)

| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | +11.11 | 47 | 0 | +0.043 | 9.15 |
| 1 | 2 | +11.06 | 43 | 1 | -0.260 | 10.94 |
| 5 | 10 | +13.40 | 109 | 29 | -0.846 | 9.18 |
| 10 | 20 | +0.78 | 22 | 8 | -0.481 | 0.84 |
| 25 | 50 | +1.35 | 20 | 12 | -0.695 | 2.52 |
| 50 | 100 | +13.20 | 18 | 14 | -0.691 | 21.39 |
| 100 | 200 | -6.47 | 16 | 16 | -1.259 | -17.85 |

### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)

| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `zero_maker_0bp` | `pessimistic_q0` | 0.0 / 4.0 | +13.40 | 0.43 | 109 | 9.18 |
| `zero_maker_0bp` | `neutral_q50` | 0.0 / 4.0 | +13.40 | 0.43 | 109 | 9.18 |
| `stress_1bp` | `pessimistic_q0` | 1.0 / 4.5 | +0.29 | 9.07 | 62 | 0.25 |
| `stress_1bp` | `neutral_q50` | 1.0 / 4.5 | +0.29 | 9.07 | 62 | 0.25 |
| `vip0_2bp` | `pessimistic_q0` | 2.0 / 5.5 | -7.70 | 3.54 | 12 | -5.85 |
| `vip0_2bp` | `neutral_q50` | 2.0 / 5.5 | -7.70 | 3.54 | 12 | -5.85 |
