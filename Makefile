PYTHON ?= .venv/bin/python
TARGET ?= ethusdc

.PHONY: build test check study study-last-week live-shadow live-paper

build:
	cargo build --release

test: build
	cargo test
	$(PYTHON) -m pytest tests/python -v

check: test
	git diff --check

study: build
	$(PYTHON) -m isonade.cli --preset binance --pairs solusdc ethusdc btcusdc --ollama-model llama3.2:latest

study-last-week: build
	$(PYTHON) -m isonade.cli --preset bybit_last_week --pairs bybit_solusdt bybit_ethusdt bybit_btcusdt --report-name LAST_WEEK_REPORT.md --ollama-model llama3.2:latest

live-shadow: build
	$(PYTHON) -m isonade.live_shadow --target $(TARGET) --duration-sec 30

live-paper: build
	$(PYTHON) -m isonade.live_shadow --target $(TARGET) --duration-sec 0 --log-events
