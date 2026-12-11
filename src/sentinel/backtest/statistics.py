"""Inference on trade results in R. Floats are fine here: nothing below sizes a position."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import NormalDist, fmean, pstdev

__all__ = [
    "Summary",
    "bootstrap_ci",
    "deflated_sharpe",
    "max_drawdown",
    "probability_of_ruin",
    "sharpe",
    "summarise",
]

_N = NormalDist()
_EULER = 0.5772156649015329
_MIN_SAMPLE = 10


@dataclass(frozen=True, slots=True)
class Summary:
    n: int
    expectancy: float
    ci_low: float
    ci_high: float
    win_rate: float
    profit_factor: float
    max_drawdown: float


def bootstrap_ci(
    rs: Sequence[float], *, level: float = 0.95, block: int = 5, draws: int = 2000, seed: int = 7
) -> tuple[float, float]:
    """Block bootstrap of the mean, keeping streaks together."""
    n = len(rs)
    if n < 2:
        return (-math.inf, math.inf)
    rng = random.Random(seed)  # noqa: S311 - reproducible statistics, not security
    means = []
    for _ in range(draws):
        sample: list[float] = []
        while len(sample) < n:
            start = rng.randrange(n)
            sample.extend(rs[(start + k) % n] for k in range(block))
        means.append(fmean(sample[:n]))
    means.sort()
    tail = (1 - level) / 2
    return means[int(tail * draws)], means[min(draws - 1, int((1 - tail) * draws))]


def max_drawdown(rs: Sequence[float]) -> float:
    total = peak = worst = 0.0
    for r in rs:
        total += r
        peak = max(peak, total)
        worst = max(worst, peak - total)
    return worst


def summarise(rs: Sequence[float]) -> Summary:
    if not rs:
        return Summary(0, 0.0, -math.inf, math.inf, 0.0, 0.0, 0.0)
    gains = sum(r for r in rs if r > 0)
    losses = -sum(r for r in rs if r < 0)
    low, high = bootstrap_ci(rs)
    return Summary(
        n=len(rs),
        expectancy=fmean(rs),
        ci_low=low,
        ci_high=high,
        win_rate=sum(1 for r in rs if r > 0) / len(rs),
        profit_factor=gains / losses if losses else math.inf,
        max_drawdown=max_drawdown(rs),
    )


def sharpe(rs: Sequence[float]) -> float:
    sd = pstdev(rs) if len(rs) > 1 else 0.0
    return fmean(rs) / sd if sd else 0.0


def deflated_sharpe(rs: Sequence[float], *, trial_sharpes: Sequence[float]) -> float:
    """Probability that the true Sharpe is positive after trying ``len(trial_sharpes)``
    variants (Bailey and Lopez de Prado). Zero when there is too little data to say."""
    n, trials = len(rs), max(1, len(trial_sharpes))
    sd = pstdev(rs) if n >= _MIN_SAMPLE else 0.0
    if not sd:
        return 0.0
    mean, sr = fmean(rs), sharpe(rs)
    skew = fmean(((r - mean) / sd) ** 3 for r in rs)
    kurt = fmean(((r - mean) / sd) ** 4 for r in rs)
    benchmark = 0.0
    if trials > 1:
        best_of_luck = (1 - _EULER) * _N.inv_cdf(1 - 1 / trials) + _EULER * _N.inv_cdf(
            1 - 1 / (trials * math.e)
        )
        benchmark = pstdev(trial_sharpes) * best_of_luck
    variance = 1 - skew * sr + (kurt - 1) / 4 * sr * sr
    if variance <= 0:
        return 0.0
    return _N.cdf((sr - benchmark) * math.sqrt(n - 1) / math.sqrt(variance))


def _ruined(
    rng: random.Random, sample: Sequence[float], risk: float, halt: float, trades: int
) -> bool:
    equity = peak = 1.0
    start = 0
    for i in range(trades):
        if i % 5 == 0:
            start = rng.randrange(len(sample))
        equity *= max(0.0, 1 + risk * sample[(start + i % 5) % len(sample)])
        peak = max(peak, equity)
        if equity <= peak * (1 - halt):
            return True
    return False


def probability_of_ruin(
    rs: Sequence[float],
    *,
    risk_fraction: float,
    halt_drawdown: float = 0.10,
    trades: int = 100,
    paths: int = 4000,
    seed: int = 11,
) -> float:
    """Chance of reaching the halt drawdown within ``trades`` trades, on a sample shifted
    down to its lower 80% bound. No data means no reassurance: the answer is 1."""
    if len(rs) < _MIN_SAMPLE:
        return 1.0
    low, _ = bootstrap_ci(rs, level=0.80)
    shift = low - fmean(rs)
    sample = [r + shift for r in rs]
    rng = random.Random(seed)  # noqa: S311 - reproducible statistics, not security
    ruined = sum(_ruined(rng, sample, risk_fraction, halt_drawdown, trades) for _ in range(paths))
    return ruined / paths
