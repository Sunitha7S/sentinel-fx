"""The research protocol of docs/06 section 2.2, run end to end.

Variants are chosen on in-sample data only, confirmed on validation data, and then judged on
the locked out-of-sample period. The report states pass or fail per criterion. The result is
exploratory: it can rule a family out of paper trading, and never rule one in.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from statistics import fmean
from typing import Any, Final

from sentinel.backtest.statistics import deflated_sharpe, sharpe, summarise
from sentinel.backtest.trades import WARMUP, CostModel, TradeOutcome, build_candidate, simulate
from sentinel.domain.rates import PAIRS, RateHistory
from sentinel.strategy.detectors.daily import DETECTORS, FAMILIES, Detector

__all__ = [
    "IN_SAMPLE_END",
    "LOOKBACK",
    "MIN_OOS_TRADES",
    "OOS_START",
    "run_detector",
    "run_research",
]

IN_SAMPLE_END: Final = date(2021, 12, 31)
OOS_START: Final = date(2024, 1, 1)
MIN_OOS_TRADES: Final = 30
LOOKBACK: Final = 320
"""How many closes a detector is shown. Live and backtest use the same number."""

type Outcomes = Sequence[TradeOutcome]


def run_detector(history: RateHistory, detector: Detector, costs: CostModel) -> list[TradeOutcome]:
    """Every trade of one detector: signal from fixes before ``i``, fill at fix ``i``."""
    out: list[TradeOutcome] = []
    for symbol in PAIRS:
        mids = history.mids(symbol)
        busy_until: date | None = None
        for i in range(WARMUP, len(mids)):
            day = history.days[i]
            if busy_until is not None and day < busy_until:
                continue
            closes = mids[max(0, i - LOOKBACK) : i]
            side = detector.find(closes)
            if side is None:
                continue
            candidate = build_candidate(
                symbol=symbol,
                side=side,
                detector=detector.detector_id,
                closes=closes,
                mid=mids[i],
                day=day,
                costs=costs,
            )
            outcome = None if candidate is None else simulate(history, candidate, i, costs)
            if outcome is not None:
                out.append(outcome)
                busy_until = outcome.exit_day
    out.sort(key=lambda o: (o.exit_day, o.symbol))
    return out


def _rs(outcomes: Outcomes, start: date | None = None, end: date | None = None) -> list[float]:
    return [
        float(o.r)
        for o in outcomes
        if (start is None or o.entry_day >= start) and (end is None or o.entry_day <= end)
    ]


def _mean(rs: Sequence[float], otherwise: float = 0.0) -> float:
    return fmean(rs) if rs else otherwise


def _walk_forward(by_variant: Mapping[str, Outcomes], first: int, last: int) -> list[float]:
    """Mean R per half-year, using the variant that did best in the two years before it."""
    results = []
    for year in range(first + 2, last + 1):
        for start, end in (
            (date(year, 1, 1), date(year, 6, 30)),
            (date(year, 7, 1), date(year, 12, 31)),
        ):
            train_from = date(start.year - 2, start.month, 1)
            # Only trades already closed when the test window opens may inform the choice.
            scores = {
                name: _mean(
                    [
                        float(o.r)
                        for o in trades
                        if o.entry_day >= train_from and o.exit_day < start
                    ],
                    float("-inf"),
                )
                for name, trades in by_variant.items()
            }
            test = _rs(by_variant[max(scores, key=lambda n: scores[n])], start, end)
            if test:
                results.append(fmean(test))
    return results


@dataclass(frozen=True, slots=True)
class Criterion:
    name: str
    passed: bool
    observed: str


def _judge(
    history: RateHistory, chosen: Detector, runs: Mapping[str, Outcomes], trials: Sequence[float]
) -> tuple[list[Criterion], list[float]]:
    """Every criterion of the bar, for the chosen variant."""
    mine = runs[chosen.detector_id]
    oos = _rs(mine, OOS_START)
    validation = [float(o.r) for o in mine if IN_SAMPLE_END < o.entry_day < OOS_START]
    s = summarise(oos)
    dsr = deflated_sharpe(oos, trial_sharpes=trials)
    walk = _walk_forward(
        {d.detector_id: runs[d.detector_id] for d in DETECTORS if d.family == chosen.family},
        history.days[WARMUP].year + 1,
        OOS_START.year - 1,
    )
    positive = sum(1 for w in walk if w > 0) / len(walk) if walk else 0.0
    trimmed = sorted(oos)[: max(0, len(oos) - max(1, round(len(oos) * 0.05)))]
    stressed = _mean(
        _rs(run_detector(history, chosen, CostModel(stress=Decimal(2))), OOS_START), -1.0
    )
    nearby = [
        _mean(_rs(run_detector(history, chosen.scaled(f), CostModel()), OOS_START), -1.0)
        for f in (Decimal("0.8"), Decimal("1.2"))
    ]
    criteria = [
        Criterion("enough out-of-sample trades", s.n >= MIN_OOS_TRADES, f"n={s.n}"),
        Criterion("validation expectancy > 0", _mean(validation) > 0, f"{_mean(validation):+.3f}R"),
        Criterion("OOS expectancy > +0.10R", s.expectancy > 0.10, f"{s.expectancy:+.3f}R"),
        Criterion(
            "95% CI above zero, or DSR > 0.9",
            s.ci_low > 0 or dsr > 0.9,
            f"CI [{s.ci_low:+.3f}, {s.ci_high:+.3f}], DSR {dsr:.2f}",
        ),
        Criterion("profit factor > 1.2", s.profit_factor > 1.2, f"{s.profit_factor:.2f}"),
        Criterion("max drawdown < 15R", s.max_drawdown < 15, f"{s.max_drawdown:.1f}R"),
        Criterion("60% of walk-forward windows positive", positive >= 0.60, f"{positive:.0%}"),
        Criterion("survives doubled costs", stressed >= 0, f"{stressed:+.3f}R"),
        Criterion("survives losing its best 5%", _mean(trimmed) > 0, f"{_mean(trimmed):+.3f}R"),
        Criterion(
            "survives parameters +/-20%",
            min(nearby) > 0,
            ", ".join(f"{x:+.3f}R" for x in nearby),
        ),
    ]
    return criteria, oos


def _segment(rs: Sequence[float]) -> dict[str, Any]:
    return {"n": len(rs), "expectancy": round(_mean(rs), 4)}


def run_research(history: RateHistory) -> dict[str, Any]:
    runs = {d.detector_id: run_detector(history, d, CostModel()) for d in DETECTORS}
    in_sample = {name: _rs(trades, None, IN_SAMPLE_END) for name, trades in runs.items()}
    trials = [sharpe(rs) for rs in in_sample.values()]
    families: dict[str, Any] = {}
    for family in FAMILIES:
        variants = [d for d in DETECTORS if d.family == family]
        chosen = max(variants, key=lambda d: _mean(in_sample[d.detector_id], float("-inf")))
        criteria, oos = _judge(history, chosen, runs, trials)
        mine = runs[chosen.detector_id]
        families[family] = {
            "chosen": chosen.detector_id,
            "passed": all(c.passed for c in criteria),
            "criteria": [asdict(c) for c in criteria],
            "in_sample": {d.detector_id: _segment(in_sample[d.detector_id]) for d in variants},
            "neutral_fill_oos_expectancy": round(
                _mean(_rs(run_detector(history, chosen, CostModel(neutral_fills=True)), OOS_START)),
                4,
            ),
            "oos_expectancy": round(_mean(oos), 4),
            "oos_per_pair": {
                s: _segment(_rs([o for o in mine if o.symbol == s], OOS_START)) for s in PAIRS
            },
            "oos_rs": [round(r, 4) for r in oos],
        }
    return {
        "schema": 1,
        "history_sha256": history.sha256,
        "first_day": history.days[0].isoformat(),
        "last_day": history.days[-1].isoformat(),
        "n_variants_tested": len(DETECTORS),
        "in_sample_end": IN_SAMPLE_END.isoformat(),
        "oos_start": OOS_START.isoformat(),
        "families": families,
        # Reference rates are not a VerifiedDataset (INV-DATA-VERIFIED-ONLY): this evidence can
        # reject a detector but never approve one, whatever the criteria say (ADR 0018).
        "grade": "EXPLORATORY",
        "approved_detectors": [],
    }
