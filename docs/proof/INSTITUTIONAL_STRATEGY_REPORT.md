# Institutional Strategy Research & Risk Committee Report

**Document ID:** `IC-MEMO-HFT-IBKR-2026-11`  
**Subject:** Multi-Regime Quantitative Evaluation — Adaptive Equity Trend + Idle T-Bill Overlay, Inverse-Volatility Multi-Asset Sleeve, Intraday Microstructure (G0–G3), Execution Slicing & Fail-Closed Control Architecture  
**Committee Determination:** **`CONDITIONAL / UNPROVEN — APPROVED FOR OFFLINE SIMULATION & READ-ONLY PAPER OBSERVATION ONLY (NO LIVE TRADING)`**  
**Canonical Evidence Checksums:**
- Institutional 10Y/5Y/Microstructure Study (`ic_study_results.json`): `7c0d42d229a6a0f4312c52a287a497f6d46c627b8c7fd8342ac11d57ddf2b3a1`
- System-Wide Market-Condition Stress Proof (`stress_results.json`): [`OFFLINE_STRESS_PROOF.md`](OFFLINE_STRESS_PROOF.md)

> **Mandatory Disclosure & Scope (`AGENTS.md`):** Every return series, order-flow tape, and fill path analyzed in this report is generated deterministically in offline software (`external_network_calls: 0`, `live_orders_enabled: false`, `strategy_validation: "unproven"`). Modeled transaction costs (1×/2×/5× slip/spread/impact + per-share commissions) and T+1 cash settlement constraints are explicitly enforced, but **synthetic performance never establishes live market edge, alpha persistence, or production capital readiness**.

---

## 1. Executive Summary & Committee Gate Scorecard

This memorandum evaluates the complete `HFT-IBKR` quantitative stack across institutional multi-year horizons (`2,520`-session single-asset macro equity tape; `1,260`-session aligned four-asset portfolio; `6`-session intraday quote-flow study) and adversarial infrastructure failure drills.

| Committee Pillar / Gate | Scope Evaluated | Primary Empirical / Structural Result | Committee Status |
| --- | --- | --- | --- |
| **G0 · Economics & Capital Capacity** | `$10k` to `$2.5M` settled T+1 cash scaling | Identifies `settled_cash_turnover` infeasibility at `$10k` (20sh×5 / 100sh×10); break-even move compresses from `8.20 bps` (`$55k`) to `2.00 bps` (`$2.5M`). | **Bounded (Declared)** |
| **G1 / G2 · Equities Trend (10Y)** | `2,310` post-warmup sessions (6 macro regimes, 2× cost) | Institutional Overlay earns `13.58%` CAGR (`1.38` Sharpe, `15.03%` Max DD, `1.22x` turnover) vs Buy & Hold `6.96%` CAGR (`0.63` Sharpe, `46.69%` Max DD). | **Pass (Synthetic)** |
| **Overfit & Selection Firewalls** | CPCV (`15` splits), WF (`10` folds), Bootstrap (`1,500`), Sealed 2.5y Holdout | **Flags lookback overfitting risk (`PBO = 0.60` unconstrained)**; frozen single-hypothesis 2.5y sealed holdout achieves `18.04%` CAGR (`7.65%` DD vs `22.84%` B&H); `98.53%` bootstrap DD reduction. | **Caution Flag Raised** |
| **Cross-Asset Portfolio (5Y)** | `SPY` + `TLT` + `GLD` + defensive `SHV` (`1,200` sessions, T+1) | Inverse-vol allocation delivers `6.80%` CAGR, `1.49` Sharpe, `4.25%` Max DD (`235d` UW) vs Equal-Hold `5.19%` CAGR, `0.86` Sharpe, `15.48%` Max DD (`623d` UW). | **Pass (Synthetic)** |
| **G1 / G2 · Intraday Microstructure** | 6-model Ridge (`1s/10s/60s` × `A/B`) + 12-cell latency matrix + noise stress | Selects `A_10s` (`$40.00/d` sealed net); edge collapses `-55%` to `$18.00/d` at `1000ms` latency; pure noise and `$0.14` wide spreads are rejected (`family_rejected=True`). | **Pass (Synthetic)** |
| **G3 · Execution, Control & Custody** | Almgren–Chriss, `A01–A14`, SQLite crash latches, Read-Only IBKR capture | `OUTBOUND_RATE_CAP`, `ORDER_EFFICIENCY_BREACH`, GTD expiry, `RECONCILIATION_REQUIRED` crash recovery, latched halt memory, and mismatched broker balance rejection all enforced fail-closed. | **Verified Offline** |
| **Closed-Loop Paper OMS & Sizing** | `DecisionLedger` -> Almgren–Chriss -> `OfflineRuntime` -> T+1 -> Broker -> `eta_hat`; Vol-Targeting & `risk_parity_corr` | `36/36` stress sessions (incl. mid-order crash drill) & `25/25` workbench sessions reconcile with `0` mismatches (`$102,377.78` NAV, `7.71 bps` IS, `eta_hat=0.17923186`). | **Verified Offline** |

---

## 2. Primary Strategy Tearsheet — 10-Year Synthetic Equities Study (2,310 Sessions)

![HFT-IBKR Institutional Tearsheet Overview — 10-Year Cumulative Equity Curve and Underwater Drawdown](screenshots/01_ic_tearsheet_overview.png)

### 2.1 Strategy Specification & Cost Model (`2×` Baseline Stress)
- **Baseline Research Rule:** Daily close-to-next-open `SMA-50` trend signal (`shares = target_fraction * nav / close`, full inventory liquidation when signal drops to `CASH`).
- **Institutional Adaptive Sleeve (`--overlay`):** `SMA-50` combined with `band_bps = 125` hysteresis around moving average, `confirm_days = 3` persistence filter, `cadence = 'weekly_end'` rebalance gating, and `cash_yield_annual_bps = 450` (4.50% modeled annualized yield accrued only on positive settled cash balances).
- **2× Modeled Friction Schedule:** Double base assumptions (`2.0 bps` half-spread, `4.0 bps` slippage, `2.0 bps` impact per side, `$0.005/sh` / `$1.00` minimum IBKR-style commission, plus exchange & SEC/TAF-style sell fees).

### 2.2 Comparative Full-Sample Performance Metrics (`2016-10-24 .. 2025-08-29`)

| Performance / Risk Metric (2× Cost Scenario) | Institutional Overlay (`SMA-50` + Filter + T-Bill) | Baseline Unfiltered Daily `SMA-50` | Buy & Hold `SPY` Benchmark |
| --- | ---: | ---: | ---: |
| **Final NAV ($100,000 Initial)** | **$321,207.12** | $262,542.22 | $185,352.75 |
| **Cumulative Return / CAGR** | **+221.21% / 13.58%** | +162.54% / 11.10% | +85.35% / 6.96% |
| **Annualized Volatility** | 9.56% | 9.54% | 11.83% |
| **Sharpe Ratio / Sortino Ratio** | **1.38 / 2.08** | 1.15 / 1.76 | 0.63 / 0.89 |
| **Maximum Drawdown / Calmar Ratio** | **15.03% / 0.90** | 24.81% / 0.45 | 46.69% / 0.15 |
| **Longest Underwater Duration / Ulcer Index** | **376d / 5.54%** | 964d / 10.69% | 639d / 14.58% |
| **Daily VaR (95% / 99%)** | -0.95% / -1.61% | -0.92% / -1.63% | -1.16% / -1.92% |
| **Daily CVaR / Expected Shortfall (95% / 99%)** | -1.36% / -2.07% | -1.34% / -2.05% | -1.66% / -2.46% |
| **Omega Ratio / Tail Ratio** | 1.31 / 1.16 | 1.26 / 1.19 | 1.11 / 1.01 |
| **Market Exposure / Executed Trades** | 67.75% / **13 trades** | 64.94% / 127 trades | 100.00% / 1 trade |
| **Annualized Turnover** | **1.22×** | 13.45× | 0.08× |
| **2× Fees + Friction / Idle Cash Yield** | `$216.84 + $1,607.02` / **`$25,198.90`** | Higher churn drag / $0 | Minimal / $0 |
| **Cost Multiplier Stability (1× / 2× / 5× Return)** | `+222.88% / +221.21% / +216.09%` | Monotonic | Monotonic |

![Immutable Standalone Static Research Audit Viewer (quant_view) on 10-Year Study](screenshots/06_quant_view_static_report.png)

**Key Takeaway on Turnover & Cost Resilience:** Filtering daily noise with weekly cadence (`weekly_end`), a `125 bps` hysteresis band, and `3`-day confirmation reduces trade count by **89.8%** (`127 -> 13` trades) and annualized turnover by **11×** (`13.45× -> 1.22×`). Even under **5× modeled friction**, cumulative 10-year synthetic return declines modestly from `+222.88%` (1×) to `+216.09%` (5×) because average holding periods exceed multiple quarters.

---

## 3. Macro Regime Attribution & Cross-Asset Multi-Asset Portfolio (5-Year Study)

![Macro Regime Attribution, 5-Year Multi-Asset Portfolio, Walk-Forward Folds, and Parameter Surface](screenshots/02_ic_regimes_robustness.png)

### 3.1 Six-Regime Attribution Analysis (2× Costs)
Institutional performance must be decomposed across incompatible market physics rather than judged on aggregate CAGR alone:

1. **Regime I · Low-Vol Expansion (`2016-10-24..2018-06-01`):** Institutional `+24.66%` (`6.68%` DD) slightly trails Buy & Hold `+34.65%` (`7.78%` DD) due to entry confirmation lag and minor rebalance delays.
2. **Regime II · Sideways Whipsaw Chop (`2018-06-04..2019-05-21`):** **Structural Weakness Confirmed.** Repeated ~28-session reversals whip both Baseline (`-9.05%`, `13.53%` DD) and Institutional Overlay (`-9.09%`, `13.77%` DD), though both cut severity by roughly half versus Buy & Hold (`-23.68%`, `28.77%` DD).
3. **Regime III · Flash Crash & V-Rebound (`2019-05-22..2020-05-07`):** Buy & Hold suffers a `-26.63%` drawdown during the acute 35-day crash; trend exits hold drawdown to **`4.18%`** (Institutional `+35.86%`, Baseline `+54.97%` via faster daily re-entry).
4. **Regime IV · Post-Crisis Expansion (`2020-05-08..2021-10-19`):** Institutional captures `+23.84%` (`5.10%` DD) cleanly, outperforming Baseline (`+12.31%`) which took extra whipsaw exits.
5. **Regime V · Inflation Rate-Hike Bear (`2021-10-20..2023-03-31`):** **Critical Overlay Value.** Unfiltered daily `SMA-50` takes recurring bear-market-rally whipsaws (`-16.44%`, `20.13%` DD), while the Institutional Overlay stays predominantly in T-bill cash earning 450 bps and finishes **`+11.19%`** (`9.22%` DD) vs Buy & Hold `-5.10%` (`14.18%` DD).
6. **Regime VI · Sealed Out-of-Sample Holdout (`2023-04-03..2025-08-29`, 630d):** Strictly unseen during selection/tuning; Institutional returns **`+51.39%` cum / `18.04%` CAGR** (`7.65%` max DD, `1.92` Sharpe, `3.01` Sortino, `119d` max underwater) vs Buy & Hold `+26.84%` / `9.98%` CAGR (`22.84%` max DD, `0.92` Sharpe, `311d` underwater).

### 3.2 Five-Year Inverse-Volatility Multi-Asset Portfolio (`SPY`, `TLT`, `GLD`, Defensive `SHV`)

![Live Interactive Operator Workbench Executing Multi-Asset 5-Year Portfolio](screenshots/07_workbench_multi_asset.png)

Evaluated over `1,200` post-warmup sessions (`2021-03-29..2025-10-31`) on `$250,000` starting settled cash with T+1 sale-proceed settlement blocking same-day cash recycling (`400 bps` cash yield):
- **Inverse-Vol Portfolio (2× cost):** Final NAV `$341,998.43` (`+36.80%`, `6.80%` CAGR), **`4.49%` annualized vol**, **`1.49` Sharpe**, **`2.24` Sortino**, **`4.25%` max drawdown** (`1.60` Calmar, `235d` max underwater, `$5,792.36` cash yield earned across `448` rebalance trades). Cost stress remains positive at `1× (+39.40%)`, `2× (+36.80%)`, and `5× (+29.23%)`.
- **Equal-Weight Buy & Hold (2× cost):** Final NAV `$318,128.47` (`+27.25%`, `5.19%` CAGR), `6.10%` vol, `0.86` Sharpe, **`15.48%` max drawdown** (`623d` max underwater — heavily penalized during the synthetic 2022-style simultaneous SPY+TLT tightening cycle).

---

## 4. Overfitting Firewalls, Parameter Stability & Workbench Audit

![Live Interactive Operator Workbench Running Single-Asset Trend, CPCV & Walk-Forward Folds](screenshots/04_workbench_research_lab.png)

An honest risk committee rejects cherry-picked single-parameter equity curves. Running `quant_research.robustness` and our `3 × 4` pre-holdout surface exposed important limitations:

1. **Parameter Surface Fragility Without 3-Day Confirmation (`confirm=2` grid):**
   In the `Lookback ∈ {20, 50, 100} × Band ∈ {0, 75, 125, 250 bps}` pre-holdout grid (shown in Section 2 of the Tearsheet), unfiltered daily SMAs cluster reliably (`SMA-20`: `6.34%` CAGR / `0.74` Sharpe; `SMA-50`: `10.57%` / `1.06`; `SMA-100`: `12.52%` / `1.27`), whereas adding intermediate weekly bands with `confirm_days=2` introduces timing sensitivity (`SMA-50 @ 75 bps` drops to `2.55%` CAGR). Parameter choice (`confirm_days=3, 125 bps`) MUST remain frozen in pre-registration (`protocol.json` + SQLite `frozen_selections`) — never re-tuned against holdout outcomes.
2. **CPCV Probability of Backtest Overfitting (`PBO = 0.60`, `15` purged/embargoed splits):**
   Across `[20, 50, 100, 150]` lookbacks, `cpcv_evaluate` measures `PBO = 0.60` (60% of in-sample Sharpe winners underperform the median OOS rank) despite `DSR = 0.9862`. This proves **multi-lookback optimization on a single macro path exhibits selection variance**, reinforcing the architectural rule that holdout release is irreversible and single-use.
3. **Chronological Walk-Forward (`10` expanding folds) & Moving-Block Bootstrap (`1,500` resamples, `block=20d`):**
   - Expanding walk-forward combined pre-holdout OOS return is `+20.84%` vs `+4.94%` Buy & Hold (outperforming strongly in crash Fold 2 `+2.15%` vs `-14.94%` and Fold 4 `+18.54%` vs `-6.58%`, while lagging in choppy/rebound transition Folds 5, 8, and 10).
   - Paired block resampling (`samples = 1500`) estimates `94.73%` probability of total-return outperformance (median `+132.26%`, p95 `+271.43%`, **p05 `-2.93%`**) and **`98.53%` probability of lower maximum drawdown** than Buy & Hold.

---

## 5. Microstructure (G0–G3), Optimal Execution & Fail-Closed Control Governance

![Microstructure 12-Cell Latency Surface, G0 Capital Scaling & Almgren-Chriss Impact Frontier](screenshots/03_ic_microstructure_execution.png)

### 5.1 Intraday L1 Microstructure & Honest Rejections
- **Six-Model Selection:** Across pure stdlib Ridge candidates (`A_1s`, `B_1s`, `A_10s`, `B_10s`, `A_60s`, `B_60s`), `evaluate_six_models` selects `A_10s` (`$40.00/day` validation & sealed net before recurring costs). `A_60s`/`B_60s` yield `$0.00` because 60-second holding windows miss the 12-second order-flow impulse cycle.
- **12-Cell Latency × Feed-Delay Surface (`quant_microstructure.replay` & live `quant_app` view):** Raising execution latency from `10 ms` to `500 ms` drops net PnL from `$40.00` to `$28.00` (`-30%`), and at `1,000 ms` cuts PnL by **`-55%` (`$18.00`)**; on shorter tapes in `quant_app`, `1000ms` delay flips net PnL from `+$1.00` to `-$2.20`. (Note: `(10ms, 500ms feed delay)` shows `$58.00` strictly as an artifact of periodic tick-phase alignment prior to execution latency hitting `500–1000ms`.)
- **Falsification / Null Tests ([OFFLINE_STRESS_PROOF.md](OFFLINE_STRESS_PROOF.md)):** Pure pseudo-random noise and wide `$0.14`-spread tapes are both rejected completely (`family_rejected=True`, zero trades placed); Alpaca JSONL quote intake safely converts crossed/zero quotes into `status='gap'` records without hallucinating features.

![Live Operator Workbench G1/G2 Microstructure 12-Cell Heatmap](screenshots/05_workbench_microstructure.png)

### 5.2 G0 Capacity Scaling & Almgren–Chriss Execution Slicing
- **G0 Settled-Cash Barrier:** A `$10,000` cash account fails T+1 turnover limits (`infeasible: ['settled_cash_turnover']`, `funding_bound = 0`) even on modest 20sh×5 trip sizes; moving from `$55k` to `$600k` and `$2.5M` compresses break-even required move from **`8.20 bps`** down to **`2.40 bps`** and **`2.00 bps`**.
- **Almgren–Chriss (`25,000` shares over `30m`, ADV `4M`):** Raising risk aversion from TWAP (`lambda=0.0`) to urgent (`lambda=0.001`) cuts trajectory shortfall standard deviation from **`$26,240.00`** to **`$19.53`** at an incremental expected impact premium of `$346.46` (`10.06 -> 10.33 bps`).

### 5.3 Order Control (`quant_control`), Durable Risk Memory (`quant_session`) & Read-Only Broker Governance (`quant_broker`)
Verified across `24/24` stress assertions in [`market_stress_suite.py`](../../scripts/market_stress_suite.py) and the full offline `unittest` suite (`make check`):
- **IBKR Pacing & Efficiency Guards:** Enforces `OUTBOUND_RATE_CAP` (`cancel_reserve_count` preserved), `ORDER_EFFICIENCY_BREACH` (OTR cap), GTD expiry cancellation (`GTD_EXPIRED`) without premature cash un-reservation, and immediate `HALTED` transition on `market_data_farm_disconnect`.
- **Crash-Restart Coherent Reconciliation:** Reloading an unfinished journal forces `RECONCILING` + `UNKNOWN_OUTCOME` on resting orders and blocks `reset` (`RECONCILIATION_REQUIRED`) until 4 coherent snapshots restore matching cash & inventory.
- **Persistent Drawdown Latch:** `DecisionLedger` preserves `entry_halted=True` across invalid `STALE_QUOTE` sessions (`mark_valid=False`) and fresh process restarts (`DRAWDOWN_LIMIT`), while never blocking position exits.
- **Read-Only Broker Isolation:** `ReadOnlyTransportProxy` raises `InputError` on `placeOrder`, `capture-paper` forces `orders_enabled=false` & `trading_readiness='blocked'` with RAM-only `PAPER_PRIMARY` aliasing, and `reconcile_shadow_against_broker` traps open orders, cash drift, and position mismatches.

### 5.4 Closed-Loop Offline Paper OMS, Exposure Sizing & Empirical Impact Calibration

![Live Operator Workbench Closed-Loop Paper OMS Reconciliation](screenshots/08_workbench_closed_loop_oms.png)

- **Closed-Loop End-to-End Parity (`quant_session.paper_loop`):** Chains `DecisionLedger` -> Almgren–Chriss parent slicing (`slice_shadow_proposal`) -> deterministic `OfflineRuntime` child order simulation (with optional crash-restart `RECONCILING` recovery) -> `T+1` cash settlement tracking -> read-only broker capture & state reconciliation -> empirical shortfall calibration (`calibrate_execution_model`).
  - **Stress Drill (`stress_results.json`):** Reconciles **`36/36`** sessions with **`0`** mismatches (`$0.00` cash and position drift), **`3`** parent orders / **`3`** child fills, **`crash_restart_reconciled=True`**, and calibrated **`eta_hat=3.31343284`**.
  - **Live Workbench Run (`08_workbench_closed_loop_oms.png`, `examples/synthetic_spy_daily.csv`):** Reconciles **`25/25`** sessions with **`0`** mismatches (`Orders: FALSE`, `1` parent / `3` child fills, **`7.71 bps`** empirical implementation shortfall, **`eta_hat=0.17923186`**, closing NAV **`$102,377.78`**, settled cash `$19,986.18`, `703` shares, `$12.42` fees, `$49.21` slippage). Note: `Crash drill reconciled: false` on that default UI run solely because no signal transition occurred on the default `start_idx + 2` drill day; forced mid-order crash recovery is exercised on `days[25]` in the automated stress suite and `tests/test_institutional_upgrades.py`.
- **Causal Exposure & Correlation Sizing Extensions:** Added optional causal inverse-volatility scaling (`vol_target_fractions` / `target_vol_annual`, verified de-risking turbulent market entries in `OFFLINE_STRESS_PROOF.md`) and pairwise correlation-penalized risk parity (`risk_parity_corr` in `quant_research.portfolio`) while keeping frozen single-hypothesis protocol baselines unchanged.

---

## 6. Committee Verdict & Mandatory Gate Requirements Before Any Live Capital

The Investment & Risk Committee records an explicit **`NO LIVE AUTHORIZATION`** ruling at this stage. Promoting any component beyond offline simulation and passive read-only observation requires clearing every remaining real-world blocker:

1. **Multi-Decade Historical Survivorship-Clean Calibration:** Replace synthetic paths with licensed SIP / institutional consolidated equities & Treasury feeds covering actual macro crises, halt auctions, corporate splits, and dividend ex/pay microstructure.
2. **Calibrated Fill & Borrow/Financing Model:** Measure actual paper-account implementation shortfall (`analyze_shortfall`) against quoted spread/impact assumptions; `0.005/sh` + illustrative bps are hypotheses, not broker invoices.
3. **Out-of-Sample Forward Paper Audit (`quant_broker reconcile`):** Accumulate extended unattended paper-gateway observation logs reconciled daily against `DecisionLedger` / `MultiAssetLedger` to retire `COHERENCE_NOT_CERTIFIED` and `CASH_FUNDING_POLICY_UNVERIFIED`.
4. **Independent Legal, Tax, Pattern-Day-Trader & Account-Eligibility Sign-Off:** Explicitly authorize account permissions, margin/cash rules, and capital limits outside software defaults.
