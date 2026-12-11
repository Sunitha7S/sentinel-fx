"""The learning agent: what happened to every candidate, taken or not.

It resolves shadow trades against later fixes, compares blocked with allowed candidates,
watches each detector for decay, and drafts proposals. It changes nothing. Segment means are
shrunk toward the overall mean so that a handful of trades cannot look like a discovery.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import timedelta
from statistics import fmean
from typing import Any, Final

from sentinel.backtest.statistics import bootstrap_ci
from sentinel.backtest.trades import MAX_HOLD_FIXES, CostModel, TradeOutcome, simulate
from sentinel.domain.decision import Outcome, ShadowTradeRecord, SignalCandidate
from sentinel.domain.rates import RateHistory

__all__ = ["Segment", "drifting", "lesson_report", "resolve", "segments"]

SHRINKAGE: Final = 20
MIN_PROPOSAL_SAMPLE: Final = 40
_CUSUM_SLACK: Final = 0.25
_CUSUM_ALARM: Final = 8.0

type Resolved = tuple[ShadowTradeRecord, TradeOutcome]


def resolve(records: Iterable[ShadowTradeRecord], history: RateHistory) -> list[Resolved]:
    """Resolved shadow trades, oldest first. Unfinished ones are left out."""
    index = {day: i for i, day in enumerate(history.days)}
    latest = {r.candidate_id: r for r in records}
    out: list[Resolved] = []
    for r in latest.values():
        entry = index.get(r.created_at.date())
        if entry is None:
            continue
        candidate = SignalCandidate(
            candidate_id=r.candidate_id,
            symbol=r.symbol,
            side=r.side,
            detector=r.detector,
            entry=r.entry,
            stop_loss=r.stop_loss,
            take_profit=r.take_profit,
            created_at=r.created_at,
            expires_at=r.expires_at,
            expected_hold=timedelta(days=MAX_HOLD_FIXES),
        )
        outcome = simulate(history, candidate, entry, CostModel())
        if outcome is not None:
            out.append((r, outcome))
    return sorted(out, key=lambda x: (x[1].exit_day, x[0].candidate_id))


@dataclass(frozen=True, slots=True)
class Segment:
    name: str
    n: int
    mean_r: float
    shrunk_r: float
    ci_low: float | None
    ci_high: float | None


def segments(groups: Mapping[str, Sequence[float]]) -> list[Segment]:
    everything = [r for rs in groups.values() for r in rs]
    overall = fmean(everything) if everything else 0.0
    out = []
    for name, rs in sorted(groups.items()):
        n, mean = len(rs), fmean(rs)
        weight = n / (n + SHRINKAGE)
        low, high = bootstrap_ci(rs) if n > 1 else (None, None)
        out.append(Segment(name, n, mean, weight * mean + (1 - weight) * overall, low, high))
    return out


def drifting(rs: Sequence[float]) -> bool:
    """One-sided CUSUM: has the recent run been worse than zero for too long?"""
    level = 0.0
    for r in rs:
        level = max(0.0, level - r - _CUSUM_SLACK)
        if level >= _CUSUM_ALARM:
            return True
    return False


def lesson_report(records: Iterable[ShadowTradeRecord], history: RateHistory) -> dict[str, Any]:
    everything = list(records)
    resolved = resolve(everything, history)
    by: dict[str, dict[str, list[float]]] = {
        "detector": defaultdict(list),
        "pair": defaultdict(list),
        "sole_blocking_rule": defaultdict(list),
        "kernel_outcome": defaultdict(list),
    }
    for record, outcome in resolved:
        r = float(outcome.r)
        by["detector"][record.detector].append(r)
        by["pair"][record.symbol].append(r)
        by["kernel_outcome"][record.decision_outcome.value].append(r)
        if record.decision_outcome is Outcome.BLOCKED and len(record.blocking_rules) == 1:
            by["sole_blocking_rule"][record.blocking_rules[0]].append(r)
    proposals = []
    for s in segments(by["detector"]):
        if s.n >= MIN_PROPOSAL_SAMPLE and s.ci_high is not None and s.ci_high < 0:
            proposals.append(
                {
                    "kind": "DETECTOR_DISABLE",
                    "target": s.name,
                    "evidence": f"n={s.n}, mean {s.mean_r:+.2f}R, 95% CI below zero",
                    "status": "for human review; nothing has been changed",
                }
            )
    return {
        "candidates_recorded": len({r.candidate_id for r in everything}),
        "candidates_resolved": len(resolved),
        "segments": {name: [asdict(s) for s in segments(groups)] for name, groups in by.items()},
        "drift_alarms": sorted(n for n, rs in by["detector"].items() if drifting(rs)),
        "too_few_to_judge": sorted(
            n for n, rs in by["detector"].items() if len(rs) < MIN_PROPOSAL_SAMPLE
        ),
        "proposals": proposals,
    }
