# ADR 0016 — Historical market-data source after OANDA and Dukascopy were ruled out

- **Status:** proposed
- **Date:** 2026-10-07
- **Supersedes (if accepted):** the "primary" and "declared fallback" choices in ADR 0012. The
  provider port, read-only rule and spread/completeness definitions of ADR 0012 stand.

## Context

M2.1 Step 4 (first real-data validation) is blocked:

- **OANDA** does not accept new clients resident in India, so no practice token can be
  obtained. This is the runbook's regional-access failure path.
- **Dukascopy**, the fallback named in ADR 0012, was reviewed against its website Terms of Use.
  They forbid automated tools ("scraper", "robot", "bot") without prior written consent,
  forbid using the information to construct or store a database, and license downloads for
  personal, non-commercial use only. An automated downloader writing into PostgreSQL is
  exactly what those terms prohibit. It was not implemented.

A replacement must satisfy all of:

1. accepts a natural person resident in India;
2. permits automated access (API or bulk files, not manual browsing);
3. permits local storage of the data;
4. permits reproducible research and backtesting with it (non-display use);
5. provides historical **bid and ask** FX prices, M1 or finer, ideally from 2015.

And it must fit the Sentinel FX invariants: fail-closed ingestion, Decimal-only prices
(INV 6), read-only providers (INV-MD-READONLY), one source per series
(INV-MD-SINGLE-SOURCE), reproducible sealed snapshots (INV-DATA-SNAPSHOT/SEALED) and the
quality gates (INV-DATA-QUALITY-GATED).

## Evaluation

Evidence was read on 2026-10-07 from each provider's own public pages. "Unverified" means the
public pages did not settle the point; it must be confirmed in writing before acceptance.
This is an engineering reading of terms, not legal advice.

| | Interactive Brokers | Tick Data, LLC | Massive (Polygon), Individual plan | TrueFX (Integral) | HistData.com | Dukascopy |
|---|---|---|---|---|---|---|
| Accepts India | **Yes**: Interactive Brokers India Pvt. Ltd. serves Indian residents; market data may be received even for products the account may not trade | Unverified (sells data worldwide; confirm) | Yes (eligibility excludes only US-embargoed countries) | Unverified (free registration) | Yes (anonymous) | n/a |
| Automated access | **Yes**: TWS API / IB Gateway, `reqHistoricalData` | Yes: TickAPI, or file delivery | Yes: REST API and flat files | No API; monthly file downloads after login | Manual downloads | **Forbidden** without written consent |
| Local storage | Not prohibited in pages read; **unverified**, confirm in writing | Yes: product is delivered as files for client databases; licence text not public | Market Data Terms: "strictly for display use only" unless otherwise agreed | Unverified (terms behind login) | Unverified | **Forbidden** ("may not be used to construct a database") |
| Research / backtesting | Not prohibited in pages read; **unverified** | Yes: research is the product's stated purpose | **Forbidden**: no "non-display use" or derivative works incl. "investment strategy" without a licence | Unverified | Unverified; no warranty | Personal non-commercial only |
| Bid and ask | **Yes**: separate `BID` and `ASK` bar types for Forex, 1-min bars | Yes: tick-by-tick bid & ask (pre-built 1-min bars are bid only) | Yes: quotes | Yes: tick bid/ask | M1 bars **bid only**; ask only in tick files | Yes |
| Historical depth | Unverified for FX 1-min; measured by `reqHeadTimestamp` | From 2008-05-01 | "10+ years" | From ~2009 (unverified) | From ~2000 (unverified) | From ~2003 |
| Cost | Account required; FX data fees for the Indian entity unverified (minimum-equity rules for subscriptions exist) | Quote-based, not public | USD 49/month (Individual); Business pricing on request | Free | Free | Free |
| Provenance | IB IDEALPRO quotes (its own venue) | 95+ contributors, documented | Third-party providers | Integral OCX ECN | Unnamed broker feed | Dukascopy ECN |

**Rejected:**
- **Massive (Individual):** its terms forbid exactly the use we need (non-display, strategy).
  A Business licence might allow it at unknown cost; not pursued unless the others fail.
- **HistData.com:** bid-only bars, unnamed source, fixed EST clock with no DST, no licence or
  warranty. Fails criterion 5 at bar level and the provenance needs of reproducible research.
- **TrueFX:** no API and terms that could not be read before registering. It can be
  re-evaluated once the terms are read, but it fails criterion 2 as published.
- **Dukascopy:** terms forbid automated access and databases (see Context).

**Shortlist:**

**Interactive Brokers.** Verified: an entity for Indian residents, receipt of market data
independent of trading eligibility, an API with separate 1-minute `BID` and `ASK` bars for
Forex. Unverified: storage/backtesting permission in the market-data agreement, FX data fees
for the Indian entity, and 1-minute depth back to 2015. Engineering concerns:
- the TWS API is a *trading* API. INV-MD-READONLY must hold by construction: log in with a
  paper account, enable IB Gateway's "Read-Only API" setting, and allow-list the client's
  outgoing message types (contract details, head timestamp, historical data, cancel) in code,
  with an architecture test that no order class is imported;
- prices arrive as text on the wire but the official client decodes them to binary floats.
  The client must keep the wire text and build `Decimal`s from it, or prove that the decoded
  values round-trip exactly at the instrument's tick size; floats must never reach `Candle`;
- no volume for Forex: `tick_volume` would be 0 on every bar, so `zero_volume` would flag
  every bar. That is a qc_v1 review item, not a schema change;
- pacing: 1-minute bars come one trading day per request, about 12,000 requests for two
  pairs × bid/ask since 2015, under a soft throttle. That means several hours, done once;
- bid and ask bars come from separate requests. They are joined by timestamp, and a minute
  present on one side only is rejected and counted, never filled.

**Tick Data, LLC.** A research-data vendor: static, documented, contributor-sourced tick
bid/ask from 2008, delivered as files. Best invariant fit (no network at research time,
perfect reproducibility from checksummed files, no trading surface at all). Unverified:
sale to India, licence terms, and price, which is quote-based and likely much higher.
Bid and ask 1-minute bars would be aggregated by us from ticks: deterministic, but derived
data whose rule must be versioned in the source identity.

## Decision (proposed)

Adopt **Interactive Brokers (IDEALPRO historical bars via IB Gateway)** as the M2.1
historical source, **conditional on all of** the following before any code is written:

1. IBKR confirms in writing (support ticket) that a non-professional client may store
   historical FX bid/ask bars locally and use them for personal, non-commercial research
   and backtesting, and states any fee for FX market data on the Indian entity.
2. A one-off manual depth check in IB's own tools (or a read-only `reqHeadTimestamp`
   probe once approved) shows 1-minute `BID` and `ASK` history for EUR.USD and USD.JPY
   from 2015-01-01 or earlier. If it starts later, the operator decides whether the shorter
   history covers enough regimes (ADR 0012 option A) or moves to Tick Data.
3. The read-only design above (paper login, Read-Only API, outgoing-message allow-list,
   Decimal-exact prices) is accepted as the INV-MD-READONLY mechanism for this provider.

If condition 1 or 2 fails, **Tick Data, LLC** is next: request a quote and the licence,
and confirm sale to India.

Unchanged by this ADR: the provider port, the schema, the dataset format, qc_v1 and every
invariant. The series source would be registered as `ibkr-idealpro`; nothing from another
source exists, so there is no mixing.

## Consequences

- Step 4 stays blocked until condition 1 is met; no ingestion code before approval.
- Estimated effort after approval: 5–8 days. That covers the Gateway setup runbook, the
  allow-listed read-only client with Decimal-exact parsing, bid/ask join and pacing, a
  provider check equivalent to `provider-check` (probes: head timestamp, a 2015 day, a
  recent day, a Sunday open, 25 December, both DST changeovers, alignment of D1 to
  17:00 New York), and tests against a fake gateway. A one-off ingestion of several hours
  follows.
- Operational dependency: IB Gateway must run locally during ingestion. Research and
  snapshots never need it, because they read frozen data only.
- A broker data feed is not a specialist data product. IB says so in its own pacing
  documentation. The quality gates and the Step 4 review exist to catch the consequences.
- Separate from data: OANDA's refusal reflects Indian rules on retail FX trading with
  overseas brokers. Those rules bear on M10 (execution) far more than on research data, and
  need qualified advice before the roadmap assumes any foreign broker for execution.
