"""Plain-language explanation of a verdict, built only from recorded facts."""

from __future__ import annotations

from collections.abc import Sequence

from sentinel.domain.agents import Confidence
from sentinel.domain.decision import RiskDecision, SignalCandidate

__all__ = ["blocking_reasons", "explain"]


def blocking_reasons(decision: RiskDecision) -> tuple[str, ...]:
    return tuple(f"{r.rule_id}: {r.message}" for r in decision.rule_results if r.blocks)


def explain(
    c: SignalCandidate,
    *,
    approved: bool,
    confidence: Confidence,
    reasons: Sequence[str],
    uncertainty: Sequence[str],
) -> str:
    lines = [
        f"{'PAPER TRADE ALLOWED' if approved else 'TRADE BLOCKED'}: "
        f"{c.side} {c.symbol} from {c.detector}",
        f"entry {c.entry:f}, stop {c.stop_loss:f}, target {c.take_profit:f}",
        f"confidence: {confidence}",
    ]
    lines += [f"blocked by {r}" for r in reasons]
    lines += [f"uncertainty: {u}" for u in uncertainty]
    return "\n".join(lines)
