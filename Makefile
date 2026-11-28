PYTHON ?= python3

.PHONY: test check build demo app
test:
	$(PYTHON) -m unittest discover -s tests -v

check: test
	$(PYTHON) -m compileall -q quant_core quant_research quant_control quant_local quant_data quant_view quant_session quant_economics quant_microstructure quant_evidence quant_execution quant_broker quant_app scripts tests
	git diff --check

build:
	$(PYTHON) scripts/build.py

demo:
	$(PYTHON) scripts/demo.py

app:
	$(PYTHON) -m quant_app
