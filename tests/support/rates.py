"""Synthetic reference rates and an offline world for the desk."""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from sentinel.desk.service import DeskService
from sentinel.domain.rates import RateFix, RateHistory, fix_time
from sentinel.domain.snapshots import CalendarSnapshot, CurrencyNewsRisk, NewsRiskSnapshot
from sentinel.domain.types import Currency, SnapshotId

START = date(2023, 1, 2)


def weekdays(n: int, start: date = START) -> list[date]:
    days: list[date] = []
    day = start
    while len(days) < n:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def history(n: int = 420, seed: int = 3) -> RateHistory:
    rng = random.Random(seed)  # noqa: S311 - test data
    usd, gbp, jpy = 1.10, 0.86, 150.0
    fixes = []
    for day in weekdays(n):
        usd, gbp, jpy = (x * (1 + rng.gauss(0.0001, 0.004)) for x in (usd, gbp, jpy))
        rates = {Currency.USD: usd, Currency.GBP: gbp, Currency.JPY: jpy}
        fixes.append(RateFix(day, {c: Decimal(f"{v:.5f}") for c, v in rates.items()}))
    return RateHistory("synthetic", tuple(fixes))


def as_csv(h: RateHistory) -> bytes:
    rows = ["Date,USD,JPY,GBP"]
    for f in reversed(h.fixes):
        rates = (f.per_euro[c] for c in (Currency.USD, Currency.JPY, Currency.GBP))
        rows.append(f"{f.day}," + ",".join(str(r) for r in rates))
    return "\n".join(rows).encode()


def quiet_calendar(at: datetime) -> CalendarSnapshot:
    return CalendarSnapshot(SnapshotId("cal"), at, (), ("a", "b"), source_agreement=True)


def quiet_news(at: datetime) -> NewsRiskSnapshot:
    return NewsRiskSnapshot(
        SnapshotId("news"),
        at,
        tuple(CurrencyNewsRisk(c, Decimal(0), tripwire_active=False) for c in Currency),
    )


class FakeWorld:
    """Stands in for ``Perception``."""

    def __init__(self, h: RateHistory) -> None:
        self.history = h
        self.broken = False

    def rates(self) -> bytes:
        return as_csv(self.history)

    def calendar(self, as_of: datetime) -> CalendarSnapshot:
        if self.broken:
            raise OSError("no calendar")
        return quiet_calendar(as_of)

    def news(self, as_of: datetime) -> NewsRiskSnapshot:
        if self.broken:
            raise OSError("no news")
        return quiet_news(as_of)


class Rig:
    """A desk in a temporary directory with a movable clock."""

    def __init__(self, directory: Path, h: RateHistory | None = None) -> None:
        self.full = h or history()
        self.world: Any = FakeWorld(self.full)
        self.now = fix_time(self.full.last.day) + timedelta(minutes=30)
        self.directory = directory
        self.desk = DeskService(
            directory, clock=lambda: self.now, perception=cast("Any", self.world)
        )

    def up_to(self, i: int) -> None:
        """Make fix ``i`` the newest one, half an hour ago."""
        self.world.history = self.full.until(self.full.days[i])
        self.now = fix_time(self.full.days[i]) + timedelta(minutes=30)

    def started(self) -> Rig:
        self.desk.open()
        self.desk.refresh()
        return self
