# NVDA readiness report for November 30, 2026

Prepared November 29, 2026, Eastern time.

## Pre-open status

The configured Alpaca Paper API account authenticated successfully and reported
no positions or open orders. Alpaca reported NVDA as active and tradable. The
broker clock agreed with the local clock, and the Alpaca IEX WebSocket accepted
subscriptions to NVDA quotes and trading status. The next regular session is
Monday, November 30, 9:30 a.m.–4:00 p.m. ET. These checks verified the API path
before the market opened. [Alpaca Paper](https://docs.alpaca.markets/us/docs/paper-trading)
· [Alpaca IEX stream](https://docs.alpaca.markets/us/docs/real-time-stock-pricing-data)

A one-time local service is scheduled for **9:31 a.m. ET** to verify that a
fresh, valid NVDA quote arrives through the production IEX market-data endpoint.
The service and its sleep inhibitor were active at the final check on November
29. Keep the workstation powered on, connected, and signed in. The service
records its result locally and exits. A successful quote check confirms market
data delivery, while strategy validation and broker-order testing have their
own release criteria.

## Strategy and trade outlook

The strategy checks NVDA on **15-second quote bars**. It looks for a strong
60-second move above the preceding five-minute range, a 30–65% pullback, and a
break above the pullback highs. The spread must be at most two cents and the
expected reward after modeled costs must cover the modeled risk. Trades use
one whole share. The strategy attempts to exit at the impulse high, below the
pullback low, or after a planned 180-second hold. The daily cap is 20 entry
attempts. [Strategy specification](../plans/nvda-intraday-strategy.md)

| Development session | IEX eligible decisions | SIP comparison eligible decisions | Signals and simulated round trips |
| --- | ---: | ---: | ---: |
| November 25, regular session | 659 / 882 (74.7%) | 854 / 882 (96.8%) | 0 on each feed |
| November 27, early close | 593 / 761 (77.9%) | 680 / 761 (89.4%) | 0 on each feed |

Both IEX samples fell below the study's 80% coverage criterion. The updated
handling of brief locked or crossed quotes restored SIP indicator coverage.
The entry rules still produced zero trades with either feed. Neither session
is eligible for validation or the sealed holdout.

**Expected automated orders on November 30 under the current configuration are
zero.** Only the quote verification is scheduled. Five to twenty completed
round trips per full session is the design target. Two development sessions
with zero fills provide no empirical estimate of average trade frequency or
profitability.

## Before paper automation

1. Run the registered 120-session historical study using independent validation
   and holdout dates. Check net results after modeled fees, delay, and spread,
   as well as observed trading frequency.
2. Complete the matching 20-session prospective IEX shadow review.
3. Confirm whole-share immediate-or-cancel limit order support for the intended
   Alpaca Paper account. Exercise order acceptance and reconciliation in an
   authorized paper rehearsal. [Alpaca order-type availability](https://docs.alpaca.markets/us/docs/orders-at-alpaca)

`make check build demo` passed with 105 tests and a deterministic offline
demo. The paper entry and exit integration, ambiguous submission recovery,
and order guards were tested with a simulated broker. Use the
[setup guide](../../SETUP.md) and [Paper runbook](nvda-paper-runbook.md) for the
operator commands.
