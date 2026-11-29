# NVDA intraday research

A 15-second NVDA impulse-and-pullback strategy, with quote replay, a registered
historical study, and read-only market observation. Position size is one share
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
- [Retained synthetic control and diagnostics](docs/reference/components.md)

The intraday workflow has no order-submission command. Alpaca paper access is
read-only and market observation records signals. Historical results, a full
prospective shadow cohort, and a tested paper order adapter are separate
milestones.
