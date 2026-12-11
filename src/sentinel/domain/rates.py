"""Official daily reference rates: the licensed, zero-cost price history (ADR 0017).

A ``RateHistory`` holds one euro reference fix per day and currency, and derives pair mids
from it. It is valid by construction (dates strictly increasing, prices positive, no
implausible move, no long hole) and content-addressed. It carries no bid, ask, high, low or
intraday information: anything that needs those is modelled elsewhere, and says so.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from functools import cached_property
from types import MappingProxyType
from typing import Final
from zoneinfo import ZoneInfo

from sentinel.domain.canonical import sha256_hex
from sentinel.domain.types import Currency, DomainError, to_decimal

__all__ = [
    "MAX_DAILY_MOVE",
    "MAX_GAP_DAYS",
    "PAIRS",
    "RateFix",
    "RateHistory",
    "RateQualityError",
    "fix_time",
]

PAIRS: Final = ("EUR_USD", "GBP_USD", "USD_JPY")
"""Pairs with reference prices, a central-bank calendar and a news source (ADR 0017)."""
REQUIRED: Final = (Currency.USD, Currency.GBP, Currency.JPY)
MAX_DAILY_MOVE: Final = Decimal("0.12")
MAX_GAP_DAYS: Final = 7
_QUANTUM: Final = {"EUR_USD": "0.00001", "GBP_USD": "0.00001", "USD_JPY": "0.001"}
_FRANKFURT: Final = ZoneInfo("Europe/Berlin")
_SATURDAY: Final = 5


class RateQualityError(DomainError):
    """The history violates a quality gate. Nothing is repaired; the data is refused."""


def fix_time(day: date) -> datetime:
    """The concertation time of a fix: 14:15 Frankfurt, in UTC."""
    return datetime.combine(day, time(14, 15), tzinfo=_FRANKFURT).astimezone(UTC)


@dataclass(frozen=True)
class RateFix:
    day: date
    per_euro: Mapping[Currency, Decimal]

    def __post_init__(self) -> None:
        rates = {}
        for ccy, value in self.per_euro.items():
            rate = to_decimal(value, field=f"{self.day} {ccy}")
            if rate <= 0:
                raise RateQualityError(f"{self.day} {ccy}: rate must be positive, got {rate}")
            rates[ccy] = rate
        missing = [c.value for c in REQUIRED if c not in rates]
        if missing:
            raise RateQualityError(f"{self.day}: missing {', '.join(missing)}")
        if self.day.weekday() >= _SATURDAY:
            raise RateQualityError(f"{self.day}: a fix cannot fall on a weekend")
        object.__setattr__(self, "per_euro", MappingProxyType(rates))

    def mid(self, symbol: str) -> Decimal:
        r = self.per_euro
        if symbol == "EUR_USD":
            value = r[Currency.USD]
        elif symbol == "GBP_USD":
            value = r[Currency.USD] / r[Currency.GBP]
        elif symbol == "USD_JPY":
            value = r[Currency.JPY] / r[Currency.USD]
        else:
            raise DomainError(f"no reference price for {symbol!r}")
        return value.quantize(Decimal(_QUANTUM[symbol]), rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class RateHistory:
    source: str
    fixes: tuple[RateFix, ...]

    def __post_init__(self) -> None:
        if not self.source.strip():
            raise RateQualityError("a history needs a source")
        if not self.fixes:
            raise RateQualityError("a history needs at least one fix")
        for a, b in zip(self.fixes, self.fixes[1:], strict=False):
            if b.day <= a.day:
                raise RateQualityError(f"dates not strictly increasing: {a.day} then {b.day}")
            if b.day - a.day > timedelta(days=MAX_GAP_DAYS):
                raise RateQualityError(f"hole of {(b.day - a.day).days} days after {a.day}")
            for ccy in REQUIRED:
                move = abs(b.per_euro[ccy] / a.per_euro[ccy] - 1)
                if move > MAX_DAILY_MOVE:
                    raise RateQualityError(f"{b.day} {ccy}: implausible move of {move:.2%}")

    def __len__(self) -> int:
        return len(self.fixes)

    @property
    def last(self) -> RateFix:
        return self.fixes[-1]

    @cached_property
    def days(self) -> tuple[date, ...]:
        return tuple(f.day for f in self.fixes)

    @cached_property
    def _mids(self) -> dict[str, tuple[Decimal, ...]]:
        return {s: tuple(f.mid(s) for f in self.fixes) for s in PAIRS}

    def mids(self, symbol: str) -> tuple[Decimal, ...]:
        """Daily mids, oldest first, aligned with ``days``."""
        try:
            return self._mids[symbol]
        except KeyError:
            raise DomainError(f"no reference price for {symbol!r}") from None

    @cached_property
    def sha256(self) -> str:
        fixes = [[f.day, {c: f.per_euro[c] for c in REQUIRED}] for f in self.fixes]
        return sha256_hex({"source": self.source, "fixes": fixes})

    def until(self, day: date) -> RateHistory:
        """The history as it was known at the end of ``day``."""
        return RateHistory(self.source, tuple(f for f in self.fixes if f.day <= day))

    def revisions(self, newer: RateHistory) -> tuple[date, ...]:
        """Days whose published value changed or vanished between this history and ``newer``."""
        later = {f.day: f for f in newer.fixes}
        changed = []
        for f in self.fixes:
            other = later.get(f.day)
            if other is None or any(other.per_euro[c] != f.per_euro[c] for c in REQUIRED):
                changed.append(f.day)
        return tuple(changed)
