# ADR 0018 — Daily strategies: tested, no edge, exploratory only

- **Status:** proposed
- **Date:** 2026-12-11

## Context

The designed strategies need H1/H4 bars. With daily fixes (ADR 0017) only daily versions can
be tested. Two families with eight parameter variants were fixed in code before any result was
seen, and judged by docs/06 §2.2.

## Result

History to 2026-12-10, `history_sha256`
`fec731588a531820e8a27d858d5704eab09fe39fc08fe08a7d3325c04f3b8865`:

| Family (variant chosen in sample) | OOS trades | OOS expectancy | 95% CI | Profit factor |
|---|---|---|---|---|
| trend_pullback_d1 [10,200] | 144 | −0.341R | −0.681 to +0.022 | 0.67 |
| structure_break_retest_d1 [55,5] | 51 | −0.503R | −1.011 to +0.056 | 0.49 |

**Neither has an edge.** A stop is only noticed at the next fix while a target is capped, so
the fill model is pessimistic. A diagnostic with neutral fills still loses (−0.148R and
−0.334R), so the model is not the explanation. The out-of-sample period is now open:
tuning against it would be self-deception.

## Decision

1. The desk runs in SHADOW mode as a monitoring and risk tool, as docs/06 §2.2 prescribes.
2. Research on reference rates is **exploratory**: it can reject a detector, never approve one.
   `run_research` always returns an empty approved list (INV-EVIDENCE-01).
3. The critic vetoes any trade whose maximum hold exceeds the policy's event horizon. The
   policy looks 4 hours ahead; these strategies hold up to 10 days. The policy is not widened.

## Conflict for the owner to decide

INV-DATA-VERIFIED-ONLY says historical data reaches research code only as a `VerifiedDataset`.
That type needs candles, PostgreSQL and an APPROVED quality configuration; none of these
exists for reference rates (`qc_v1` is provisional). `RateHistory` has its own gates and hash,
but it is **not** a `VerifiedDataset`, so this research departs from the letter of that
invariant. Its wording and tests are unchanged, and point 2 removes any consequence. The owner
should either accept a second verified type for reference rates or have this research removed.
