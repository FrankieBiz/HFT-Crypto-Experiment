# Isonade Institutional HFT Backtest Report

## Architecture & Methodology
- **Core Engine:** Compiled Rust (`hft_core` + `hft_cli`) discrete-event simulator with fixed-point `1e-8` accounting and exact `i128` P&L/fee math.
- **Data Source:** Bybit 200-level L2 order book (`ob200`) + Bybit `trades` led by Binance Futures & Spot `aggTrades`.
- **Strategy:** `HawkesHybrid` — Dynamic Cross-Asset Basis Lead-Lag + O(1) Bi-Directional Hawkes Toxicity Shield + Causal ML Meta-Predictor (`Ridge`/`MLP`/`GBDT` + Toxicity Logistic Hazard) + Avellaneda-Stoikov Inventory Skew.
- **Execution Realism:** Separate `feed_latency_ms`, `order_latency_ms`, `cancel_latency_ms`, full cancel-fill race exposure during in-flight cancels, Post-Only (`GTX`) cross rejection, and strictly pessimistic L1 queue-ahead depletion (`cancel_ahead_ratio = 0.0` by default; `aggTrades` only).
- **Split Discipline:** Train `2026-11-22..2026-11-24` -> Validation `2026-11-25` -> **Sealed OOS Test `2026-11-26..2026-11-28`**.

## Engine Compute Benchmark (Core Ultra 9 386H)
- **Throughput:** `740,704` ticks/sec (`4,054,602` ticks in `5474.0 ms`)
- **In-Loop Strategy + ML Inference Latency:** avg `1162 ns` (`1.16 µs`), p99 `1,708 ns` (`1.71 µs`)

## Pair: SOLUSDT (Leader: SOLUSDT)
- **Selected Causal ML Model:** `mlp` | Val IC: `0.3010` | Val R²: `0.08132` | Toxic Separation: `0.5187`

### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)

| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_mm` | -1504.05 | -1500.23 | 3.82 | 12,807 | 177.8 | -198.02 | 0.000 | 1504.05 | +0.824 | -1.996 | -1.175 | 9 | -0.4222 |
| `ofi_taker` | -1502.32 | -228.22 | 1274.11 | 2,410 | 33.4 | -107.83 | 0.000 | 1502.32 | -0.952 | -0.083 | -6.535 | 0 | -0.5335 |
| `hawkes_hybrid_parametric` | -519.54 | -518.76 | 0.78 | 4,457 | 61.9 | -85.20 | 0.000 | 519.54 | +0.788 | -2.123 | -1.335 | 496 | -0.1496 |
| `hawkes_hybrid_ml` | -40.28 | -40.22 | 0.06 | 502 | 7.0 | -19.93 | 0.000 | 42.14 | +0.883 | -2.430 | -1.547 | 60 | -0.0178 |
| `hawkes_hybrid_ml_taker` | -40.28 | -40.22 | 0.06 | 502 | 7.0 | -19.93 | 0.000 | 42.14 | +0.883 | -2.430 | -1.547 | 60 | -0.0178 |

### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)

| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | -64.50 | 651 | 0 | -1.256 | -27.63 |
| 1 | 2 | -57.85 | 652 | 14 | -1.211 | -26.28 |
| 5 | 10 | -40.28 | 502 | 60 | -1.547 | -19.93 |
| 10 | 20 | -119.80 | 1,038 | 177 | -1.474 | -47.10 |
| 25 | 50 | -77.61 | 628 | 192 | -1.471 | -34.87 |
| 50 | 100 | -246.50 | 2,080 | 1,186 | -1.381 | -95.97 |
| 100 | 200 | -121.36 | 896 | 561 | -1.275 | -68.30 |

### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)

| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `zero_maker_0bp` | `pessimistic_q0` | 0.0 / 4.0 | -40.27 | 0.04 | 502 | -19.92 |
| `zero_maker_0bp` | `neutral_q50` | 0.0 / 4.0 | -77.31 | 0.11 | 719 | -31.87 |
| `stress_1bp` | `pessimistic_q0` | 1.0 / 4.5 | -88.69 | 48.47 | 502 | -41.11 |
| `stress_1bp` | `neutral_q50` | 1.0 / 4.5 | -145.83 | 68.63 | 719 | -53.94 |
| `vip0_2bp` | `pessimistic_q0` | 2.0 / 5.5 | -137.12 | 96.90 | 502 | -57.90 |
| `vip0_2bp` | `neutral_q50` | 2.0 / 5.5 | -214.36 | 137.16 | 719 | -69.65 |

## Pair: ETHUSDT (Leader: ETHUSDT)
- **Selected Causal ML Model:** `mlp` | Val IC: `0.2723` | Val R²: `0.07111` | Toxic Separation: `0.5543`

### Sealed Out-of-Sample Strategy Ablation (72h, 5ms one-way / 10ms RTT, 0 bps Maker / 4 bps Taker, Pessimistic Queue)

| Strategy | Net P&L ($) | Gross P&L ($) | Fees ($) | Fills | Trades/Hr | Sharpe (1m ann) | DSR Prob | Max DD ($) | Spread Cap (bps) | 2s Adv Sel (bps) | 2s Net Markout (bps) | Cancel-Race Fills | MBB 15m p05 ($/min) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_mm` | -1513.85 | -1506.31 | 7.54 | 12,038 | 167.1 | -104.03 | 0.000 | 1547.56 | +0.241 | -1.090 | -0.852 | 66 | -0.4925 |
| `ofi_taker` | -1503.24 | -81.65 | 1421.59 | 2,100 | 29.1 | -88.27 | 0.000 | 1503.24 | -0.280 | -0.026 | -5.806 | 0 | -0.5496 |
| `hawkes_hybrid_parametric` | -1497.56 | -1496.24 | 1.32 | 11,505 | 159.7 | -205.29 | 0.000 | 1497.56 | +0.103 | -1.033 | -0.931 | 1,641 | -0.4114 |
| `hawkes_hybrid_ml` | -405.88 | -405.59 | 0.29 | 3,092 | 42.9 | -113.18 | 0.000 | 405.92 | +0.195 | -1.008 | -0.814 | 511 | -0.1260 |
| `hawkes_hybrid_ml_taker` | -405.88 | -405.59 | 0.29 | 3,092 | 42.9 | -113.18 | 0.000 | 405.92 | +0.195 | -1.008 | -0.814 | 511 | -0.1260 |

### Sealed OOS Latency Decay Sweep (`hawkes_hybrid_ml`)

| One-Way (ms) | RTT (ms) | Net P&L ($) | Fills | Cancel-Race Fills | 2s Net Markout (bps) | Sharpe (1m ann) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | -250.36 | 1,785 | 0 | -0.909 | -72.24 |
| 1 | 2 | -269.92 | 1,879 | 80 | -0.908 | -77.02 |
| 5 | 10 | -405.88 | 3,092 | 511 | -0.814 | -113.18 |
| 10 | 20 | -289.32 | 2,443 | 483 | -0.742 | -104.25 |
| 25 | 50 | -322.11 | 2,365 | 742 | -0.895 | -133.00 |
| 50 | 100 | -379.12 | 3,047 | 1,402 | -0.944 | -152.06 |
| 100 | 200 | -164.37 | 1,133 | 715 | -0.919 | -82.37 |

### Sealed OOS Fee & Queue Sensitivity Matrix (`hawkes_hybrid_ml`, 10ms RTT)

| Fee Regime | Queue Model | Maker/Taker (bps) | Net P&L ($) | Fees ($) | Fills | Sharpe (1m ann) |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `zero_maker_0bp` | `pessimistic_q0` | 0.0 / 4.0 | -405.80 | 0.21 | 3,092 | -113.15 |
| `zero_maker_0bp` | `neutral_q50` | 0.0 / 4.0 | -379.20 | 0.18 | 2,934 | -108.94 |
| `stress_1bp` | `pessimistic_q0` | 1.0 / 4.5 | -851.48 | 445.89 | 3,092 | -144.20 |
| `stress_1bp` | `neutral_q50` | 1.0 / 4.5 | -801.64 | 422.61 | 2,934 | -140.33 |
| `vip0_2bp` | `pessimistic_q0` | 2.0 / 5.5 | -1006.60 | 707.94 | 2,446 | -140.85 |
| `vip0_2bp` | `neutral_q50` | 2.0 / 5.5 | -1010.23 | 698.59 | 2,420 | -126.15 |
