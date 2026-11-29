# Offline Synthetic Market-Condition Stress & Verification Proof

> **Scope & Honest Disclosure (`AGENTS.md`):** Every regime and fault injection below uses deterministic **synthetic** data, zero external network calls (`external_network_calls: 0`), and `live_orders_enabled: false`. Summary percentages/dollars below are rounded to 2 decimal places from full-precision exact `Decimal` outputs stored in [`stress_results.json`](stress_results.json). These tests verify correctness, risk latches, cost accounting, fail-closed execution bounds, and overfitting firewalls in software; they **never** prove live trading profitability or production readiness.

- **Assertions passed:** `24/24` (`all_assertions_passed: True`)
- **Canonical proof digest (`summary_sha256`):** `530a73aef37f0c8d862b56fe8a8c707d9d575281ae07ad7d53b840b6c41acbcd`
- **Canonical JSON artifact:** [`stress_results.json`](stress_results.json)

## 1. Single-Asset ETF Trend vs. Buy-and-Hold (`quant_research`, 2x Cost Multiplier)

| Regime (Synthetic) | Baseline Return | Baseline Max DD | Adaptive Return | Adaptive Max DD | Buy & Hold Return | Buy & Hold Max DD | Notes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Bull Expansion (320d) | `+51.70%` | `0.23%` | `+50.48%` | `0.23%` | `+51.70%` | `0.23%` | Steady drift + quarterly dividends |
| Bear Crisis (320d) | `+4.40%` | `1.91%` | `-6.13%` | `9.56%` | `-47.07%` | `51.13%` | Prolonged -42% drawdown + exit protection |
| Sideways Whipsaw Chop (320d) | `-8.31%` | `12.41%` | `-1.04%` | `5.51%` | `-0.66%` | `5.51%` | Honest whipsaw loss in baseline vs overlay trade reduction |
| Flash Crash + Liquidity Drop (320d) | `-11.13%` | `19.59%` | `+47.39%` | `19.50%` | `+47.91%` | `19.52%` | Volume drops to 12k shares; drawdown halts entries cleanly |

- **Rising-Rate Idle Cash Yield (`rate_hike_chop`, 2x cost):** 0 bps yield return `+10.92%` vs. 400 bps cash yield return `+13.66%` (idle cash earned `$6,107.57`, cash benchmark `+4.21%`).
- **Full-Cycle Protocol & Overfitting Firewalls (`520d`):** Selected lookback `20`, sealed holdout 2x return `+23.12%` (DD `0.08%`) vs. B&H `+14.00%` (DD `8.52%`), repeated holdout release blocked=`True`.
- **Walk-Forward (`2` folds):** Combined OOS trend return `+6.45%` vs. B&H `-3.00%`; CPCV (`15` purged/embargoed splits) `PBO = 0`, `DSR = 1.000000`.
- **Interrupted Study Recovery & Readiness:** Restored `3` immutable artifacts read-only from SQLite; readiness status `proceed_to_shadow=True`, feed=`iex`.

## 2. Multi-Asset Portfolio (`SPY`, `TLT`, `GLD`, `SHV`, Inverse-Vol, T+1 Settlement)

| Regime (Synthetic 240d) | Portfolio Return (2x) | Portfolio Max DD | Equal-Hold Return | Equal-Hold Max DD | Trades | Cash Yield |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Negative-Correlation Crisis | `+11.51%` | `0.04%` | `+1.72%` | `2.31%` | `72` | `$789.83` |
| 2022-Style Stock+Bond Selloff | `+1.81%` | `1.82%` | `-15.17%` | `17.36%` | `21` | `$814.23` |

- **Rotation Churn Cost Sensitivity (`rebalance_churn_t1`, `66` trades):** 1x=`+1.84%` > 2x=`+1.27%` > 5x=`-0.40%` (2x fees `$583.08`).

## 3. HFT Microstructure, Economics (G0), and Pilot Cohort Evidence (G3)

- **Causal Impulse Tape:** Selected `A_10s`; sealed test mean daily net `$40.0000`; 12-cell latency matrix degrades from `$40.0000` (`10ms/0ms`) to `$18.0000` (`1000ms/500ms`).
- **Honest Family Rejections:** Pure-noise tape rejected (`family_rejected=True`); wide `$0.14` spread erosion rejected (`family_rejected=True`).
- **Alpaca JSONL Quote Intake & Gaps:** Parsed `30` JSONL quotes containing `3` crossed/zero-quote gaps without hallucinated signals (`28` causal observations).
- **G0 Account Scaling:** `$10k` account blocked as `infeasible` (`['settled_cash_turnover']`); `$600k` T+1 scaled account requires `2.4` bps break-even move at 100sh×10 vs `8.2` bps at 20sh×5.
- **G3 30-Day Cohorts:** Healthy=`meets_pilot_numeric_criteria`, Stress-Loss=`reject`, Outage (`outcome_bounded=false`)=`inconclusive`.

## 4. Execution Slicing, Fail-Closed Order Control, Shadow Risk-Memory, & Read-Only Broker Reconciliation

- **Almgren-Chriss Frontier (`25,000` shares):** TWAP slices=`[4167, 4167, 4167, 4167, 4166, 4166]` (E[cost]=`$12569.44`, std=`$26240.00`); Urgent (`lambda=0.002`) slices=`[24988, 12, 0, 0, 0, 0]` (E[cost]=`$12916.27`, std=`$10.19`); partial shortfall=`11.11` bps.
- **Order Control Faults:** GTD cancels=`1`, `OUTBOUND_RATE_CAP` rejections=`1`, `ORDER_EFFICIENCY_BREACH` rejections=`1`, market-data disconnect halted=`True`.
- **Journal Crash Recovery:** Restart mode=`RECONCILING` -> premature reset blocked (`RECONCILIATION_REQUIRED`) -> coherent 4-part snapshot recovers `READY` (`inv=20`, cash=`$90000.00`).
- **Durable Shadow Risk-Memory:** Day-1 `PROPOSED` sliced (`372` shares) -> Day-2 drawdown latch (`entry_halted=True`) -> Day-3 stale quote (`mark_valid=False`) preserves latch -> Day-4 process restart stays blocked (`['DRAWDOWN_LIMIT']`); Multi-Asset shadow ledger emitted `4` proposals.
- **Read-Only Broker Capture & Reconciliation:** `placeOrder` blocked=`True`, `paper_capture_status=capture_complete`, `orders_enabled=False`, `trading_readiness=blocked`, raw account leaked=`False`, matched=`True`, mismatch detections=`['UNEXPECTED_OPEN_ORDERS', 'CASH_MISMATCH', 'SETTLED_CASH_MISMATCH', 'POSITION_MISMATCH']`.
- **Closed-Loop Paper OMS Rehearsal:** `36/36` sessions reconciled with `$0.00` discrepancy (`mismatch_count=0`), `3` parent orders / `3` child fills, crash-restart recovered=`True`, empirical calibrated `eta_hat=3.31343284`.

## 5. Assertion Ledger & Package Source Identities

| Assertion | Status |
| --- | --- |
| `bull_trend_and_hold_positive` | PASS |
| `bear_crisis_protects_drawdown` | PASS |
| `sideways_chop_honest_whipsaw_and_overlay_filter` | PASS |
| `flash_crash_bounded_solvency_and_caps` | PASS |
| `causal_vol_targeting_de_risks_turbulent_entry` | PASS |
| `cash_yield_earns_in_idle_cash_regime` | PASS |
| `cpcv_wf_and_single_use_holdout` | PASS |
| `study_recovery_and_readiness_verified` | PASS |
| `multi_asset_neg_corr_cushions_crisis` | PASS |
| `multi_asset_2022_dual_selloff_defensive_exit` | PASS |
| `multi_asset_t1_cost_ladder_and_rotations` | PASS |
| `microstructure_causal_selection_and_latency_decay` | PASS |
| `microstructure_noise_family_rejected` | PASS |
| `microstructure_wide_spread_erodes_edge` | PASS |
| `alpaca_jsonl_gap_resilience` | PASS |
| `economics_account_scaling_g0` | PASS |
| `evidence_30d_verdicts` | PASS |
| `almgren_chriss_frontier_and_shortfall` | PASS |
| `control_gtd_pacing_otr_and_farm_disconnect` | PASS |
| `control_crash_restart_unknown_outcome_recovery` | PASS |
| `session_halt_latch_across_stale_and_restart` | PASS |
| `multi_asset_shadow_ledger_proposed` | PASS |
| `broker_readonly_redaction_and_reconciliation` | PASS |
| `closed_loop_paper_oms_zero_mismatch_with_crash_drill` | PASS |

### Verified Package Digests (`quant_core.serde.source_identity`)

- `quant_app`: `521a3bcc8a0304a25ad89db55746e3c4e698c88489b2f8a5ffcaa23526f9a3f1`
- `quant_broker`: `5fd3e296a5b19a1f94a38ab10f5115abd50fe2970f0cd1dae62b87c7be312769`
- `quant_control`: `09aecdcddbce7f83a5863b26ecdbbce7049f6d637c3c80200a51d068847cf415`
- `quant_core`: `dd898cfbdbae79c35d35a1bd570d30f1e85cfd78c74f1d1f193d92eebfaade59`
- `quant_data`: `61493108ebcc45392d4a5a45e130419bc5c256e60dc7abdad24b1159032b279e`
- `quant_economics`: `30346e8d2bf16a50f6b1f70319ff76e0ce3e7f64217a21647b5d777ce31217b1`
- `quant_evidence`: `36a834f9a8aad502dcc84208df64cdc6e93ff68c54d4a594c1f110c60d822553`
- `quant_execution`: `ed4cc29a7a7bb70a8833ad5870537e7d4ae5cb208d4aa39242d19e8fa5cec123`
- `quant_local`: `5789104b78029ff63eac9527076a490fe0603c1ad96ff2b37e75371de23f9d71`
- `quant_microstructure`: `4cb652b1f04745c7cd0a3734acf08c468376a77be342d1c4351eb33c24cf0b87`
- `quant_research`: `b5b678dcbd394f38fe08ca78e384fbb1b78306491cfc07b4c5df269cff38350f`
- `quant_session`: `b190df9256c967f278e2931d303d354dbb87c9268700bad3079b656ea0f737b3`
- `quant_view`: `da6dce1ee9e50406a5170a4cef00ff53541e6164c76fd7426ddd6c8053ac2bcd`
