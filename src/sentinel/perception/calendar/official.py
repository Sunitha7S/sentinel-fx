"""Economic calendar from two sources that must agree (docs/04 R-SYS-06).

1. A hand-transcribed schedule in ``config/known_schedules``.
2. The central banks' own calendar pages, read live.

For each currency the meeting days both sources show over the next ``HORIZON`` must be the
same. A page that cannot be read or parsed is a disagreement, as is a schedule whose
coverage ends inside the horizon. Either one blocks trading; neither is guessed around.
"""

from __future__ import annotations

import calendar
import html
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

import httpx
import yaml

from sentinel.domain.snapshots import CalendarSnapshot, EconomicEvent, EventTier
from sentinel.domain.types import Currency, DomainError, SnapshotId

__all__ = ["HORIZON", "PAGES", "Schedule", "fetch_pages", "load_schedule", "snapshot"]

HORIZON: Final = timedelta(days=30)
PAGES: Final[Mapping[Currency, str]] = {
    Currency.USD: "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
    Currency.EUR: "https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html",
    Currency.GBP: "https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates",
    Currency.JPY: "https://www.boj.or.jp/en/mopo/mpmsche_minu/index.htm",
}
_MONTHS: Final = {name.lower(): i for i, name in enumerate(calendar.month_abbr) if name}
_MONTH: Final = r"(Jan|Feb|Mar|Apr|May|June?|July?|Aug|Sept?|Oct|Nov|Dec)[a-z]*\.?"


@dataclass(frozen=True, slots=True)
class Schedule:
    events: tuple[EconomicEvent, ...]
    covered_through: date

    def meeting_days(self, currency: Currency) -> frozenset[date]:
        return frozenset(
            e.scheduled_at.date()
            for e in self.events
            if e.currency is currency and e.is_central_bank
        )


def load_schedule(path: Path) -> Schedule:
    try:
        data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
        covered = data["covered_through"]
        if not isinstance(covered, date):
            raise DomainError("covered_through must be a date")
        events = []
        for ccy, groups in data["events"].items():
            for g in groups:
                clock, zone = time.fromisoformat(g["time"]), ZoneInfo(g["tz"])
                for day in g["dates"]:
                    start = datetime.combine(day, clock, tzinfo=zone).astimezone(UTC)
                    events.append(
                        EconomicEvent(
                            event_id=f"{ccy}:{g['title']}:{day}",
                            currency=Currency(ccy),
                            title=g["title"],
                            tier=EventTier(g["tier"]),
                            scheduled_at=start,
                            is_central_bank=g.get("central_bank", False),
                            ends_at=start + timedelta(minutes=g.get("minutes", 0)),
                        )
                    )
    except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DomainError(f"unusable schedule {path.name}: {exc}") from exc
    return Schedule(tuple(sorted(events, key=lambda e: e.scheduled_at)), covered)


# ------------------------------------------------------------------ official pages


def _text(page: str) -> str:
    page = re.sub(r"(?s)<(script|style)\b.*?</\1>", "", page)
    page = html.unescape(re.sub(r"<[^>]+>", "|", page)).replace("\xa0", " ")
    return re.sub(r" ?(?:\| ?)+", "|", re.sub(r"\s+", " ", page))


def _day(year: int, month: str, day: str) -> date:
    return date(year, _MONTHS[month[:3].lower()], int(day))


def _fed(text: str) -> set[date]:
    found = set()
    parts = re.split(r"(\d{4}) FOMC Meetings", text)
    for year, body in zip(parts[1::2], parts[2::2], strict=False):
        rows = re.findall(rf"\|{_MONTH}(?:/{_MONTH})?\|(\d{{1,2}})(?:-(\d{{1,2}}))?\*?(?=\|)", body)
        for first_month, second_month, first, last in rows:
            found.add(_day(int(year), second_month or first_month, last or first))
    return found


def _ecb(text: str) -> set[date]:
    rows = re.findall(
        r"(\d\d)/(\d\d)/(\d{4})\|Governing Council of the ECB: monetary policy meeting"
        r"[^|]*\(Day 2\)",
        text,
    )
    return {date(int(y), int(m), int(d)) for d, m, y in rows}


def _boe(text: str) -> set[date]:
    found = set()
    parts = re.split(r"(\d{4}) (?:confirmed|provisional) dates", text)
    for year, body in zip(parts[1::2], parts[2::2], strict=False):
        for day, month in re.findall(rf"\|Thursday (\d{{1,2}}) {_MONTH}(?=\|)", body):
            found.add(_day(int(year), month, day))
    return found


def _boj(text: str) -> set[date]:
    found = set()
    parts = re.split(r"Table : (\d{4})", text)
    for year, body in zip(parts[1::2], parts[2::2], strict=False):
        # "Jan. 21 (Thurs.), 22 (Fri.)": a two-day meeting; the decision comes on the second.
        for month, last in re.findall(
            rf"{_MONTH} \d{{1,2}} \([A-Z][a-z]+\.?\), (\d{{1,2}}) \(", body
        ):
            found.add(_day(int(year), month, last))
    return found


_PARSERS: Final[Mapping[Currency, Callable[[str], set[date]]]] = {
    Currency.USD: _fed,
    Currency.EUR: _ecb,
    Currency.GBP: _boe,
    Currency.JPY: _boj,
}


def fetch_pages(client: httpx.Client) -> dict[Currency, frozenset[date] | None]:
    """Meeting days on each official page; ``None`` when a page is unusable."""
    out: dict[Currency, frozenset[date] | None] = {}
    for ccy, url in PAGES.items():
        try:
            response = client.get(url)
            response.raise_for_status()
            days = _PARSERS[ccy](_text(response.text))
        except (httpx.HTTPError, ValueError, KeyError):
            days = set()
        out[ccy] = frozenset(days) or None
    return out


def snapshot(
    schedule: Schedule, pages: Mapping[Currency, frozenset[date] | None], *, as_of: datetime
) -> CalendarSnapshot:
    start, end = as_of.date(), (as_of + HORIZON).date()
    problems = []
    if schedule.covered_through < end:
        problems.append(f"schedule only covers up to {schedule.covered_through}")
    for ccy in PAGES:
        live = pages.get(ccy)
        if live is None:
            problems.append(f"{ccy}: official calendar unavailable")
            continue
        theirs = {d for d in live if start <= d <= end}
        ours = {d for d in schedule.meeting_days(ccy) if start <= d <= end}
        if theirs != ours:
            days = ", ".join(str(d) for d in sorted(theirs ^ ours))
            problems.append(f"{ccy}: sources differ on {days}")
    nearby = tuple(
        e for e in schedule.events if abs(e.scheduled_at - as_of) <= HORIZON + timedelta(days=1)
    )
    return CalendarSnapshot(
        snapshot_id=SnapshotId(f"calendar:{as_of.isoformat()}"),
        as_of=as_of,
        events=nearby,
        sources=("known_schedule", "official_pages"),
        source_agreement=not problems,
        discrepancies=tuple(problems),
    )
