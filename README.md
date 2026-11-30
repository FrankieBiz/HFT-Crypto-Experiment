# NVDA intraday research

A 15-second NVDA impulse-and-pullback strategy, with quote replay, a registered
historical study, read-only market observation, and an Alpaca Paper adapter. Position size is one share
with long-or-cash inventory. The candidate targets 5–20 completed round trips
per full session. That range is an experimental target.

```sh
make check build demo
python3 -m quant_intraday --help
```

The demo generates invented quotes, runs a profitable-by-construction example,
and checks that two replays give byte-identical reports. It also runs the
retained generic synthetic order-control scenarios. It provides no evidence
of strategy performance on real data.

- [Strategy rules and delivery plan](docs/plans/nvda-intraday-strategy.md)
- [Setup and operating commands](SETUP.md)
- [Alpaca Paper operations and recovery](docs/operations/nvda-paper-runbook.md)
- [November 30 pre-open readiness report](docs/operations/2026-11-29-nvda-readiness-report.md)
- [Retained synthetic control and diagnostics](docs/reference/components.md)

The software can run offline and record live IEX signals. The paper order
path requires a qualifying sealed study, a qualifying 20-session shadow
review, and IOC eligibility on a dedicated Alpaca Paper account. The two
observed development sessions produced zero trades. The strategy has no
qualifying results yet.
