"""Rule-based daily setup detectors. They propose; they never decide.

A detector sees only the closes it is given. The parameter grid is fixed here, before any
result was looked at, so the number of variants tried is known exactly (ADR 0018).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from sentinel.domain.types import Side
from sentinel.indicators.daily import atr_d1, sma

__all__ = [
    "DETECTORS",
    "FAMILIES",
    "Detector",
    "Rule",
    "by_id",
    "structure_break_retest",
    "trend_pullback",
]

type Rule = Callable[[Sequence[Decimal], int, int], Side | None]


def trend_pullback(closes: Sequence[Decimal], fast: int, slow: int) -> Side | None:
    """In an established trend, price dips through the fast average and closes back."""
    if len(closes) < slow + 1:
        return None
    f, s, f_before = sma(closes, fast), sma(closes, slow), sma(closes[:-1], fast)
    if f is None or s is None or f_before is None:
        return None
    last, before = closes[-1], closes[-2]
    if f > s and last > s and before < f_before and last > f:
        return Side.LONG
    if f < s and last < s and before > f_before and last < f:
        return Side.SHORT
    return None


def structure_break_retest(closes: Sequence[Decimal], level: int, window: int) -> Side | None:
    """A recent break of an N-day extreme, followed by a return to the broken level."""
    if len(closes) < level + window + 16:
        return None
    atr = atr_d1(closes)
    if atr is None:
        return None
    base, recent = closes[-(level + window) : -window], closes[-window:]
    high, low, last, near = max(base), min(base), closes[-1], atr / 2
    if max(recent[:-1]) > high + near and 0 <= last - high <= near:
        return Side.LONG
    if min(recent[:-1]) < low - near and 0 <= low - last <= near:
        return Side.SHORT
    return None


@dataclass(frozen=True, slots=True)
class Detector:
    family: str
    rule: Rule
    a: int
    b: int

    @property
    def detector_id(self) -> str:
        return f"{self.family}[{self.a},{self.b}]@1.0.0"

    def find(self, closes: Sequence[Decimal]) -> Side | None:
        return self.rule(closes, self.a, self.b)

    def scaled(self, factor: Decimal) -> Detector:
        """The same rule with both parameters perturbed (robustness check only)."""
        return Detector(
            self.family,
            self.rule,
            max(2, int(self.a * factor + Decimal("0.5"))),
            max(3, int(self.b * factor + Decimal("0.5"))),
        )


DETECTORS: Final[tuple[Detector, ...]] = (
    *(Detector("trend_pullback_d1", trend_pullback, f, s) for f in (10, 20) for s in (100, 200)),
    *(
        Detector("structure_break_retest_d1", structure_break_retest, n, w)
        for n in (20, 55)
        for w in (5, 10)
    ),
)
FAMILIES: Final = tuple(dict.fromkeys(d.family for d in DETECTORS))


def by_id(detector_id: str) -> Detector:
    for d in DETECTORS:
        if d.detector_id == detector_id:
            return d
    raise KeyError(detector_id)
