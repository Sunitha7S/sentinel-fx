"""Indicators on daily closes. Pure, exact, and blind to everything after the last value.

There is no daily high or low in reference-rate data, so the daily range is estimated from
close-to-close moves: for a driftless random walk the expected range is twice the expected
absolute move, and an hour's range is the day's divided by the square root of 24.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from itertools import pairwise

from sentinel.domain.snapshots import VolRegime

__all__ = ["atr_d1", "atr_h1", "mean_abs_move", "regime", "shock_multiple", "sma"]

_SQRT_24 = Decimal(24).sqrt()


def sma(closes: Sequence[Decimal], n: int) -> Decimal | None:
    if n <= 0 or len(closes) < n:
        return None
    return sum(closes[-n:], Decimal(0)) / n


def mean_abs_move(closes: Sequence[Decimal], n: int = 14) -> Decimal | None:
    if n <= 0 or len(closes) < n + 1:
        return None
    tail = closes[-(n + 1) :]
    return sum((abs(b - a) for a, b in pairwise(tail)), Decimal(0)) / n


def atr_d1(closes: Sequence[Decimal], n: int = 14) -> Decimal | None:
    move = mean_abs_move(closes, n)
    return 2 * move if move else None


def atr_h1(closes: Sequence[Decimal], n: int = 14) -> Decimal | None:
    daily = atr_d1(closes, n)
    return None if daily is None else daily / _SQRT_24


def regime(closes: Sequence[Decimal], n: int = 14, lookback: int = 252) -> VolRegime | None:
    """Rank of current volatility within the past year; ``None`` without a full year."""
    if len(closes) < lookback + n + 1:
        return None
    tail = closes[-(lookback + n + 1) :]
    moves = [abs(b / a - 1) for a, b in pairwise(tail)]
    total = sum(moves[:n], Decimal(0))
    levels = [total]
    for i in range(n, len(moves)):
        total += moves[i] - moves[i - n]
        levels.append(total)
    rank = Decimal(sum(1 for v in levels if v < levels[-1])) / len(levels)
    if rank >= Decimal("0.99"):
        return VolRegime.EXTREME
    if rank >= Decimal("0.80"):
        return VolRegime.ELEVATED
    return VolRegime.LOW if rank < Decimal("0.20") else VolRegime.NORMAL


def shock_multiple(closes: Sequence[Decimal], n: int = 60) -> Decimal | None:
    """The latest absolute move as a multiple of the average of the ``n`` moves before it."""
    if len(closes) < n + 2:
        return None
    usual = mean_abs_move(closes[:-1], n)
    return abs(closes[-1] - closes[-2]) / usual if usual else None
