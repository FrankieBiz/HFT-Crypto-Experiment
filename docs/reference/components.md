# Components

- `quant_intraday` owns NVDA data intake, strategy, replay, study evaluation,
  live quote observation and paper-account inspection. [Setup guide](../../SETUP.md)
- `quant_control` is the retained generic synthetic order-control reference,
  with fixtures in [examples/control](../../examples/control). It has no broker
  transport.
- `quant_local` is an optional local environment diagnostic.
- `scripts/check_paper_gateway.py` is the standalone read-only IBKR connectivity
  diagnostic. It is independent of the NVDA workflow. [Gateway guide](../operations/paper-gateway-setup.md)
