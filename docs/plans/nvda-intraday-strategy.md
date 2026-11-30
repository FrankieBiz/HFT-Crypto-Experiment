# NVDA 15-second impulse and pullback strategy

2026-11-29 · Proposed research specification and build plan

The repository implements historical intake, replay, sealed study release,
live IEX observation, prospective feed and signal comparison, and a gated
[Alpaca Paper adapter](../operations/nvda-paper-runbook.md). The historical
and prospective acceptance cohorts and real paper-account tests are pending.

## Objective

Develop an event-driven NVDA strategy for 15-second decisions and positions
usually held for seconds to a few minutes. The intended operating range is
**5–20 completed round trips per full session** (10–40 filled entry/exit legs
before partials). This is a design target to test. A session may produce zero
trades. The engine caps entries and never relaxes gates to reach a quota. This
is retail intraday automation on the Fedora workstation. The hypothesis must
survive retail feed and order delays.

## Why NVDA

NVDA is the first and only strategy candidate. The mechanism needs active
top-of-book quotes and enough movement over a minute for a plausible
retest of the impulse high to pay trading costs. In the repository's exploratory
NVDA sample, the Arca spread averaged 1.09 cents and was one tick 91% of the
time. That is one venue on one date. Use it to justify testing the instrument
and exclude that date from the experiment. No comparison has established
that NVDA has an edge or is the best performer. SPY is a useful reference for
liquidity, but it does not participate in symbol selection or trigger NVDA orders.
Do not select a replacement ticker using the sealed data.

The previous study found that best-quote imbalance alone did not predict
enough near-term price movement to pay the spread on its small exploratory
samples. This experiment tests continuation after a pullback using a longer
horizon and explicitly charges both legs. [Nasdaq NVDA listing](https://www.nasdaq.com/market-activity/stocks/nvda)
· [Prior repository study](../research/2026-10-05-architecture-blueprint-review.md)

## Strategy rules

All thresholds below are proposed for the first registered experiment. Freeze
them before looking at strategy returns. Simulate long or cash, whole shares,
a single position, no leverage, and no overnight holdings. Use raw quote
prices and size. The intraday strategy has no indicator state across sessions.

### Entry

Compute 15-second midquote OHLC bars on the exchange calendar's regular
session grid. Use the last eligible quote received strictly before each
boundary as the close. At equal receipt timestamps preserve recorded arrival
order. A carried quote is eligible only within the freshness bound. Ignore
brief locked or crossed updates for indicator history while the previous
valid quote is fresh. Invalidate the bar when a lock or cross lasts a second,
the close is stale, or an invalid condition, known gap, halt, or clock error
affects it. Submit decisions only from the latest raw quote with positive
prices and sizes and bid below ask. Locked and crossed quotes are ineligible
for order pricing and simulated fills.

Development reruns retained the trading thresholds. On November 25 and 27,
SIP as the signal feed went from zero eligible decisions to 854/882 and
680/761. IEX eligibility stayed at 659/882 and 593/761. All four reruns
produced zero trades. Those two sessions are development-only.

Evaluate on each bar close in two windows: 10 to 120 minutes after the
regular open and 120 to 10 minutes before the regular close. Merge overlaps
into one window and obey the published early-close time. Number the just-closed
bar 0 and previous bars with negative indices.

1. **Context.** Use bars −26 through −7 for the highest midquote and median
   high–low range. Let the noise scale be the larger of that median and the
   effective price increment. Read the increment and executable order-price
   rules from verified instrument metadata before the experiment.
2. **Impulse.** Use bars −6 through −3. Measure the impulse from the close of
   bar −7 to the highest midquote in those four bars. It must make a fresh high
   above the context and be at least four noise units tall. The close of bar
   −3 must retain at least 75% of that rise.
3. **Pullback.** The lowest midquote across bars −2 and −1 must retrace 30–65%
   of the impulse. These two bars must stay strictly below the impulse high.
4. **Trigger.** Bar 0 must close above the greater of the two pullback highs,
   with its high still below the impulse high. The current spread must be
   no more than $0.02, and the latest valid quote must be at most 1 second old
   at decision time. Skip if the strategy is in cooldown or the independent
   risk gate rejects the intent.
5. **Price and costs.** Start with a buy limit at the visible ask rounded up to
   the valid order increment. Fix the target at the impulse high rounded down
   and the stop one increment below the pullback low, rounded down. Require
   target minus buy limit minus estimated non-spread round-trip costs per
   share to be at least buy limit minus stop plus those costs. Require positive
   reward and risk. This is a screening rule, with realized fills and losses
   determined by replay. Quote-based fills already charge the spread.

For example, with a $0.01 increment, suppose the impulse runs from $179.80
to $180.20 and the pullback low is $179.99 (52.5% retracement). If the
other gates pass and the trigger ask is $180.07, the target and stop are
$180.20 and $179.98. At $0.01 of non-spread cost per share for both legs,
screened reward is $0.12 per share and screened risk is $0.10 per share.
An ask of $180.09 reduces reward to $0.10 and raises risk to $0.12, so
the same setup is skipped.

### Order handling and exits

- Start at **one share** in replay and paper acceptance. Send one entry intent
  per unique impulse, identified by the session and first bar timestamp of its
  high. Use a marketable limit with IOC semantics in replay. No entry chasing.
  Confirm the selected paper adapter actually supports the order semantics
  before enabling it.
- Exit confirmed filled inventory when the eligible **bid** first reaches the
  target or falls to the stop, or **180 seconds** after receipt of the first
  entry fill, whichever occurs first. Observe those triggers on quote/timer
  events. A stop or timeout is an instruction to attempt an exit. It does not
  guarantee a fill or cap the loss. While a paper order is unresolved, look
  it up by client order ID. A pending IOC after eight seconds stops the
  runner for operator review and cancellation if needed.
- Normal exit is an IOC sell with a limit protecting against a two-increment
  drop from the current eligible bid. Retry up to two times at least one second
  apart, only after terminal confirmation and with fresh quotes, using the same
  rule applied to the new bid. An unresolved order forbids duplicate
  submission. After exhausted retries, a halt, or missing/stale quotes with
  exposure, latch recovery, alert, and reconcile. Retain and mark all residual
  inventory. Begin mandatory flattening five minutes before the scheduled close.
  A close with exposure fails the operational criterion.
- Enforce a 120-second cooldown after a terminal unfilled entry or confirmed
  flat exit, and a daily cap of 20 entry attempts. Independent risk reserves
  worst-case order cash and fees and blocks concurrent entries, unverified
  account state, invalid market data, and breaches of signed-off dollar loss
  or exposure limits. Freeze those limits in the manifest before simulation.
  The cash-mode model never recycles unsettled sale proceeds intraday. [SEC T+1
  settlement bulletin](https://www.investor.gov/introduction-investing/general-resources/news-alerts/alerts-bulletins/investor-bulletins/new-t1-settlement-cycle-what-investors-need-know)

## Data and execution evidence

Provider documentation reviewed 2026-11-29. Verify actual entitlements,
symbols, quote size units, timestamps and rate limits in a separately authorized
probe before freezing the experiment.

- **Historical replay and no-cost pilot.** Use Alpaca historical SIP quotes as
  the consolidated reference, together with IEX quotes for the no-cost signal
  input. Alpaca documents IEX-only real-time equity coverage on Basic and a
  restriction on recent SIP queries. Run the primary no-cost experiment using
  IEX to generate signals and SIP top of book as a delayed execution proxy.
  Also report a standalone IEX-feed analysis and a separately labeled SIP
  signal sensitivity. Never import future SIP observations into the IEX
  decision. Timestamp uncertainty goes into the latency stress tests.
  [Alpaca market data plans](https://docs.alpaca.markets/us/v1.1/docs/about-market-data-api)
  · [Alpaca market data FAQ](https://docs.alpaca.markets/us/docs/market-data-faq)
- **Fill simulation.** Submit after the decision and evaluate the opposing
  executable quote at order arrival. Fill only within the order limit, at
  most the whole-share floor of 10% of displayed opposing size in the base
  case. Have a 5% depth stress. Model no fills and partials explicitly.
  Never fill because a bar touched a price, assume a favorable queue position,
  or clear residual inventory to make the session appear flat. Apply the
  recorded or modeled report delay before updating strategy-visible inventory.
- **Costs and latency.** Measure distribution of feed delay, decision time,
  and paper order/report time where possible. Initially report conditional
  scenarios using 100/500 ms feed lag and 250/500/1,000 ms per order arrival,
  plus a separately applied 250/500/1,000 ms report delay, paired with the
  arrival cases. Keep 500 ms feed, 500 ms arrival and 500 ms report as a
  provisional base until independent measurement can be frozen. Use $0.005
  per share per side of adverse execution friction beyond spread as a
  provisional P&L haircut, doubled in stress, plus applicable fees and fixed
  overhead. Show a break-even cost per share and the expected fee for the
  actual intended size. These are scenarios, not measured costs. Keep fees,
  spreads and haircuts separately auditable.
- **Paper adapter.** Alpaca Paper is the implemented integration. Use one
  explicit paper host, paper-only configuration, read-only account and order
  reconciliation first, and no fallback host. Broker paper fills test plumbing
  and estimate operational timing. Alpaca describes simulated fills against
  market prices and limitations in queue position, quantity checks, slippage
  and impact. Keep paper fills separate from economic acceptance. IBKR
  documents that Lite lacks API trading, so the previously reported account
  is outside the automation path. [Alpaca paper trading](https://docs.alpaca.markets/us/docs/paper-trading)
  · [IBKR Lite API FAQ](https://www.interactivebrokers.com/support/faq/articles/76127860)

## Build sequence and acceptance criteria

| Stage | Deliverable | Verification required to advance |
| --- | --- | --- |
| 1. Data and manifest | NVDA quote importer, calendar, provenance, and coverage audit. Freeze input digests, date ranges, instrument and order rules, fee schedule, budgets, and exclusions. | Verify unit conversions and date boundaries against hand examples. Audit session completeness, quote tenure, stale time and relative IEX/SIP coverage. Exclude the previously viewed 2025-09-16 sample. Flag incomplete days as recorded failures. |
| 2. Deterministic strategy | Python signal state and event-driven replay with separate admission and fill simulation. CLI consumes a manifest and produces decision, order, fill and P&L records. | Synthetic fixtures for signal pass, each veto, cost rejection, target/stop/expiry, exact boundary, time of day, partial fill and halt. Change future quotes and confirm prior decisions are identical. Repeat replay and compare result digests. |
| 3. Economic gate | 120 eligible sessions split chronologically into 40 development, 20 validation and 60 sealed test sessions. The manifest locks the date ranges and the test before development. Any threshold change is a logged trial and only one frozen version enters the sealed test. | Compare to cash and a session/time-matched randomized-entry diagnostic using comparable sizing and risk limits. Report daily net P&L including no-trade days, number of attempts and completed trades, fill rates, turnover, net per share, drawdown and concentration. Use a predeclared moving-block bootstrap of daily net P&L with a five-session primary block and one- and ten-session sensitivity. Require a positive one-sided 95% lower bound versus cash, nonnegative stressed mean, no unresolved exposure and no risk-limit breaches. Report separately whether the median session met the 5–20 frequency target. Insufficient precision is inconclusive. |
| 4. Prospective shadow | Reuse the identical strategy and risk code with live IEX input and no broker order transport. Record local receive timestamps, decisions and delayed SIP comparisons. | Freeze the next 20 eligible sessions. Compare clock/freshness, signal frequency and simulation outcomes to the sealed test. Drill stale feed, duplicate events, reconnect, sick clock and session-end recovery. |
| 5. Paper rehearsal | Paper adapter, durable pre-submit journal, idempotent client order IDs, account reconciliation, kill control and operator runbook. | After the evidence gates and operator authorization, verify account mode, order types, pacing, cash and risk budgets. Demonstrate restart mid-order, ambiguous submit, cancel/fill race, rate limiting, kill and flatten on paper. The order loop uses one whole share and refuses fractional reports. Paper acceptance verifies the machinery. |
| 6. Live decision | Separate evidence review and access-path decision. | Consider only if economic and operational gates pass. Recheck broker-specific costs, latency, market-data rights, account/day-trading restrictions and regulatory obligations for the actual account. Keep live execution disabled unless explicitly authorized in that separate scope. |

Use the existing repository's hashed input, experiment registry and durable
journal patterns where they fit. Keep the daily SPY code and study as historical
research. New work should start in a dedicated intraday module and run on the
current workstation. Measure feed-to-decision latency and sustained replay
throughput before adding compiled components or infrastructure.

The first implementation milestone is the offline quote replay and trade
report. Display median and percentile trades per session beside net P&L per
share so trading activity and economic value can be judged together.

The current sealed evaluator requires fresh execution quotes and warmed,
eligible signal history at a minimum of 80% of entry-window boundaries in
each session. A study using too little eligible data reports inconclusive.
