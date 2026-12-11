# ADR 0017 — ECB reference rates as the zero-cost price source

- **Status:** proposed
- **Date:** 2026-12-11
- **Relates to:** ADR 0016. This does not replace its search for bid/ask minute data.

## Context

The project has no budget. Every source ADR 0016 considered needs an account, payment, or
permission that does not exist. The desk still needs real prices.

## Decision

Use the ECB euro foreign-exchange reference rates (daily since 1999). Reuse is free with
attribution ("Source: ECB statistics") and the figures unchanged, so the downloaded file is
stored byte for byte, addressed by its hash, and verified on every load. A download that
changes an already stored day is refused until the operator accepts the revision.

- **Pairs:** EUR_USD, GBP_USD, USD_JPY. These have a price, a readable central-bank calendar
  and a readable central-bank news feed. The Canadian and Australian central banks and the US
  statistics agency refuse automated requests; that refusal is respected, so AUD and CAD are
  out and US data dates are transcribed by hand from secondary pages.
- **Event time:** a decision is made as of the fix (14:15 Frankfurt). Signals use only earlier
  fixes; the calendar and news are cut off at the fix.

## Consequences

- One price a day. No spread, high, low or intraday path: spread, slippage, financing and
  hourly volatility are **modelled**, and every verdict says so.
- The price is a reference, not a quote anyone offers. The 10-second freshness rule of the
  policy is met in event time only. At wall-clock time every real order would be refused,
  which is correct: this source cannot support live trading.
- The ECB's pages do not address automated download. One small file is fetched at most hourly,
  and only until the day's fix has arrived.
