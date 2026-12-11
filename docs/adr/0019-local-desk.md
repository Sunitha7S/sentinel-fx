# ADR 0019 — A local desk: one process, one audit chain

- **Status:** proposed
- **Date:** 2026-12-11

## Context

docs/07 designs FastAPI, a web front end, PostgreSQL, Redis and Grafana. For one operator and
one price a day, on a zero budget, that is a great deal to run and to keep alive.

## Decision

- **One process** (`sentinel desk run`): prices, agents, paper account and console.
- **The audit chain is the only record of decisions.** Balance, positions, trading state and
  research evidence are computed from the hash-chained log on every operation, so no second
  copy can disagree. An anchored head detects truncation.
- **LangGraph** runs the agents in a fixed order. Any failure routes to a node that blocks
  everything. No language model chooses a path.
- **Console:** standard library, 127.0.0.1 only, read-only plus the kill switch. Loosening is
  possible only on the command line, one step at a time, with a name and a reason.
- **Kill switch:** a HALT file stops entries at once, even during a cycle; the next operation
  records it.
- **Language model:** optional, local (loopback only), and able only to raise news risk.

Live trading is not part of this. Execution stays disabled in code (ADR 0007).

## Regulatory position (India, engineering reading, not legal advice)

Residents may trade currency only through authorised persons and recognised exchanges;
offshore margin platforms are not permitted. No route was found that is compliant, free and
does not need the owner to open an account. A route through an Indian exchange broker would
need the owner's account, the exchange's algorithm registration and a static IP address.

## Consequences

- Everything runs on one computer, so it stops when the computer does. Missed fixes mark the
  book on the next start and never open trades late.
- Someone with write access to the folder could rewrite the chain *and* its head together.
  Keep backups elsewhere.
- The databases and services of docs/07 remain the design for a multi-user deployment.
