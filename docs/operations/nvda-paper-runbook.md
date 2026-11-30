# NVDA Alpaca Paper operations

## Readiness

The product supports offline replay, IEX observation, and a guarded Alpaca
Paper order loop. The paper order path is blocked until the registered
120-session study passes its economic criteria and the base case reaches the
planned frequency. The subsequent 20-session shadow review must match the
study, code, policy, and quote normalization. Its median must reach five
signals, each session must reach 80% eligible decisions, and the worst
session's 95th-percentile quote delay must be at most 500 ms.

Alpaca marks whole-share IOC limit availability as account-dependent in its
order-type table. Confirm that capability on the dedicated paper account
before enabling the order loop. Paper fills are operational evidence and
cannot establish the strategy's cost-adjusted edge. The configured order host
is `paper-api.alpaca.markets`. [Alpaca order types and IOC](https://docs.alpaca.markets/us/docs/orders-at-alpaca)
· [Create a paper order](https://docs.alpaca.markets/us/reference/postorder)
· [Paper trading assumptions](https://docs.alpaca.markets/us/docs/paper-trading)
· [Account object](https://docs.alpaca.markets/us/docs/account-plans)
· [Lookup by client order ID](https://docs.alpaca.markets/us/reference/getorderbyclientorderid)

Use one durable SQLite journal for the dedicated paper account, including
across sessions. Start flat with no open orders. Keep manual trades and other
bots out of the account during a run. Set policy cash to the cash budget
actually available for settlement. The engine also checks broker cash and it
reserves each buy from that budget without reusing same-day sale proceeds.
Keep the capture and journals in an ignored private directory.

After loading the paper keys, run `.venv/bin/python -m quant_intraday preflight`.
During regular hours add `--require-open-quote` to verify that the live IEX
subscription delivers an actionable quote. This command contacts only the
Paper read and market-data APIs. Use the historical and shadow evidence below
to assess whether the strategy can run.

## Run

Load Alpaca **paper** credentials through the environment and start from the
checkout. Use the reviewed quote-size convention and eligible quote
conditions. The example assumes share units and regular quotes.

```sh
.venv/bin/python -m quant_intraday paper-run \
  --study-manifest PATH/manifest.json \
  --study-registry PATH/study.sqlite \
  --shadow-review PATH/shadow-review.json \
  --journal PATH/paper.sqlite \
  --halt-file PATH/HALT \
  --output PATH/paper-SESSION.jsonl \
  --lot-shares 1 --condition R \
  --confirm-paper-orders --confirm-ioc-enabled
```

Start before the exchange opens to record a full capture. The runner checks
clock agreement, the current exchange session, and broker state. It submits
one-share NVDA IOC limits within the entry windows, with one position at a time.
It records each intent before transmitting it and sends it once. It verifies
the latest IEX quote again after broker reconciliation. An expired quote can
skip entry or require operator intervention for an exit.

The engine attempts to flatten before the session closes. To stop opening
positions during an active run, create the configured halt file.

```sh
touch PATH/HALT
```

A valid quote and confirmed inventory are required for the engine to attempt
liquidation. Watch the process and verify exposure in the Paper dashboard
after any feed or execution error. A submitted limit or a journal entry does
not establish a fill.

## Recover

Use the same journal and paper account after a timeout or restart. The
read-only reconciliation command looks up any unresolved client order ID
before examining inventory and the broker's order history.

```sh
.venv/bin/python -m quant_intraday paper-reconcile \
  --journal PATH/paper.sqlite --session YYYY-MM-DD
```

A rejected order, an IOC that remains unresolved after eight seconds, unexpected
inventory, stale quotes, or three unsuccessful liquidation attempts stops the
order loop. Check the order in Alpaca Paper by the saved client order ID.
Review any open order in the Paper dashboard, cancel it there if appropriate,
and verify the final fill and position. Keep the journal intact so ambiguity
cannot turn into a duplicate order. A same-session restart with confirmed
inventory is recovery-only. If you flattened manually, retain the records and
investigate the mismatch before any subsequent automated session.
