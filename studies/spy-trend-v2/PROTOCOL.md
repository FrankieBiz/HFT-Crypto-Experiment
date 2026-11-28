# SPY trend overlay research protocol (spy-trend-v2)

Conservative bounded-sleeve revision of `spy-daily-v1` (which remains preserved
byte for byte). Uses the same causal dividend-aware 100/150/200 SMA hypotheses
and IBKR Lite cost assumptions, with a 25% entry target, 30% max position cap,
and 10% latched peak-to-NAV drawdown entry halt.

Shares `.research-output/spy-daily-v1/experiments.sqlite` session claims so a
released holdout window can never be silently re-released by renaming protocols.
Also runs expanding-window walk-forward, paired moving-block resampling, and
Combinatorial Purged Cross-Validation (CPCV / PBO / DSR) diagnostics strictly on
pre-holdout development and validation sessions.
