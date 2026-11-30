# Set up NVDA intraday research

Use Python 3.11+ and GNU Make on Linux or WSL. The offline workflow uses the
Python standard library.

```sh
make check build demo
```

The demo writes its manifest and replay report to the directory printed in the
summary. To repeat a run, pass that manifest and a new report path.

```sh
python3 -m quant_intraday replay --manifest PATH/manifest.json --output PATH/replay-2.json
```

## Historical data

First verify your Alpaca entitlement and data-use terms. Provide your existing
Alpaca paper credentials through environment variables `APCA_API_KEY_ID`
and `APCA_API_SECRET_KEY`. Confirm the provider's quote-size unit and eligible quote
condition codes for the measurement period. Supply them explicitly, along with
a policy with reviewed fees, capital and risk limits. The settings in
[examples/intraday/policy.json](examples/intraday/policy.json) are synthetic demo
inputs. For provider fields and limitations see [historical quotes](https://docs.alpaca.markets/us/reference/stockquotes-1)
and [stream quote schema](https://docs.alpaca.markets/us/docs/real-time-stock-pricing-data).

```sh
mkdir -p .research-output/nvda
python3 -m quant_intraday download --session YYYY-MM-DD \
  --policy PATH/policy.json --output .research-output/nvda/YYYY-MM-DD \
  --lot-shares VERIFIED_SIZE --condition VERIFIED_CODE
```

Use `--lot-shares 1` when the provider already reports sizes in shares.
Repeat `--condition` for each approved code. Each dated directory contains
hash-identified IEX and SIP quote files and a one-session manifest. Historical
download requires a completed session at least 15 minutes old. Keep market
data and credentials outside Git.

To combine sessions, use `assemble`. Its output belongs in the common parent
of the dated input directories.

```sh
python3 -m quant_intraday assemble --output .research-output/nvda/manifest.json \
  .research-output/nvda/*/manifest.json
```

The first registered study uses 120 calendar-verified sessions in ascending
order. Freeze the entire manifest before examining returns, and use one
registry for that experiment.

```sh
python3 -m quant_intraday freeze --manifest PATH/manifest.json --registry PATH/study.sqlite
python3 -m quant_intraday evaluate --cohort development --manifest PATH/manifest.json \
  --registry PATH/study.sqlite --output PATH/development.json
```

Use `validation` and `sealed` for the other cohorts. A sealed release is
stored in the registry. If export fails after release, repeat the same command
with a new report path to recover it. Coverage and cost assumptions must be
reviewed before treating the output as evidence.

## Read-only market observation

Install `websockets==15.0.1` in a separate virtual environment for capture.

```sh
uv venv .venv
uv pip install --python .venv/bin/python 'websockets==15.0.1'
```

Pass the verified regular session bounds in UTC RFC3339 and the same policy and
quote eligibility used for historical intake. Capture keeps the receipt-time
IEX quotes and shadow signals in a JSON Lines file.

```sh
.venv/bin/python -m quant_intraday capture --open YYYY-MM-DDTHH:MM:SSZ \
  --close YYYY-MM-DDTHH:MM:SSZ --policy PATH/policy.json \
  --lot-shares VERIFIED_SIZE --condition VERIFIED_CODE --output PATH/capture.jsonl
python3 -m quant_intraday paper-status
```

An interrupted capture must be reviewed as incomplete. The status command
reports whether the paper account was active, flat, and idle at the time of
its read-only snapshots. It does not clear any order for submission.

After a sealed result permits shadow observation, select the next 20 eligible
sessions before collection. Start each capture before the regular open. Review
the completed files together for receipt delay and signal frequency.

```sh
python3 -m quant_intraday shadow-review --sealed-report PATH/sealed.json \
  --output PATH/shadow-review.json PATH/captures/*.jsonl
```

## Alpaca Paper automation

Use the read-only preflight to verify the configured Paper API account,
exchange calendar and IEX login. Add `--require-open-quote` during the regular
session to require a valid NVDA quote no more than one second old.

```sh
.venv/bin/python -m quant_intraday preflight
.venv/bin/python -m quant_intraday preflight --require-open-quote
```

Use the [paper runbook](docs/operations/nvda-paper-runbook.md) after historical
and shadow review passes. It documents account preparation, the order command,
and operator recovery.
