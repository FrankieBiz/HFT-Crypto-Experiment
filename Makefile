PYTHON ?= .venv/bin/python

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
	$(PYTHON) -m isonade.live_shadow --target solusdc --leader solusdt --duration-sec 30 --model-json .research-output/models/solusdc/model.json

live-paper: build
	$(PYTHON) -m isonade.live_shadow --target solusdc --leader solusdt --duration-sec 0 --model-json .research-output/models/solusdc/model.json --log-events
