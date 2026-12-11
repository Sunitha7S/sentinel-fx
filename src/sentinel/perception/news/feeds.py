"""Central-bank news feeds and deterministic tripwires.

Only the issuing central bank's own feed counts for a currency. A feed that cannot be read
leaves its currency without an assessment, and the risk kernel blocks any trade in it.
Headlines are untrusted text: they are matched and displayed, never executed or obeyed.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Final

import httpx

from sentinel.domain.snapshots import CurrencyNewsRisk, NewsRiskSnapshot
from sentinel.domain.types import Currency, SnapshotId
from sentinel.perception.news.merge import apply_llm_output

__all__ = ["FEEDS", "Headline", "assess", "classify", "fetch_headlines", "parse_feed"]

FEEDS: Final[Mapping[Currency, str]] = {
    Currency.USD: "https://www.federalreserve.gov/feeds/press_all.xml",
    Currency.EUR: "https://www.ecb.europa.eu/rss/press.html",
    Currency.GBP: "https://www.bankofengland.co.uk/rss/news",
    Currency.JPY: "https://www.boj.or.jp/en/rss/whatsnew.xml",
}
WINDOW: Final = timedelta(hours=48)
_MAX_BYTES: Final = 2_000_000
_MAX_CLASSIFIED: Final = 8
_TRIPWIRE: Final = re.compile(
    r"\b(emergency|unscheduled|extraordinary|intervention|swap lines?|market functioning"
    r"|liquidity (?:facility|operations?)|temporary facility|bail-?out|resolution of)\b",
    re.IGNORECASE,
)
_ATTENTION: Final = re.compile(
    r"\b(FOMC statement|monetary policy (?:decisions?|statement|summary)|bank rate"
    r"|statement on monetary policy|interest rates?)\b",
    re.IGNORECASE,
)
_ATTENTION_SCORE: Final = Decimal(25)


@dataclass(frozen=True, slots=True)
class Headline:
    currency: Currency
    title: str
    published_at: datetime


def parse_feed(currency: Currency, raw: bytes) -> tuple[Headline, ...]:
    """Parse RSS. Raises ``ValueError`` on anything malformed or suspicious."""
    if len(raw) > _MAX_BYTES:
        raise ValueError("feed too large")
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise ValueError("feed declares entities")
    try:
        root = ET.fromstring(raw)  # noqa: S314 - size-capped, entity declarations refused above
    except ET.ParseError as exc:
        raise ValueError(f"not XML: {exc}") from exc
    items = []
    for node in root.iter("item"):
        title, published = node.findtext("title"), node.findtext("pubDate")
        if not title or not published:
            continue
        stamp = re.sub(r"\sZ$", " GMT", published.strip())
        when = parsedate_to_datetime(stamp)
        if when.tzinfo is None:
            raise ValueError("feed item has no time zone")
        items.append(Headline(currency, " ".join(title.split())[:300], when.astimezone(UTC)))
    if not items:
        raise ValueError("feed has no dated items")
    return tuple(items)


def fetch_headlines(client: httpx.Client) -> dict[Currency, tuple[Headline, ...] | None]:
    """Headlines per currency; ``None`` where the feed is unusable."""
    out: dict[Currency, tuple[Headline, ...] | None] = {}
    for ccy, url in FEEDS.items():
        try:
            response = client.get(url)
            response.raise_for_status()
            out[ccy] = parse_feed(ccy, response.content)
        except (httpx.HTTPError, ValueError, TypeError):
            out[ccy] = None
    return out


def _recent(headlines: Sequence[Headline], as_of: datetime) -> list[Headline]:
    """What was public at ``as_of``, newest first. Later items would be look-ahead."""
    kept = [h for h in headlines if as_of - WINDOW <= h.published_at <= as_of]
    return sorted(kept, key=lambda h: h.published_at, reverse=True)


def assess(
    feeds: Mapping[Currency, Sequence[Headline] | None], *, as_of: datetime
) -> NewsRiskSnapshot:
    risks = []
    for ccy, headlines in feeds.items():
        if headlines is None:
            continue
        score, tripped, reasons = Decimal(0), False, []
        for h in _recent(headlines, as_of):
            if _TRIPWIRE.search(h.title):
                tripped = True
                reasons.append(f"tripwire: {h.title}")
            elif _ATTENTION.search(h.title):
                score = _ATTENTION_SCORE
                reasons.append(f"policy news: {h.title}")
        risks.append(CurrencyNewsRisk(ccy, score, tripped, tuple(reasons[:5])))
    return NewsRiskSnapshot(SnapshotId(f"news:{as_of.isoformat()}"), as_of, tuple(risks))


def classify(
    base: NewsRiskSnapshot,
    feeds: Mapping[Currency, Sequence[Headline] | None],
    model: Callable[[str], object],
) -> NewsRiskSnapshot:
    """Let a local language model raise (never lower) the score of recent headlines."""
    current = base
    recent = [h for hs in feeds.values() if hs is not None for h in _recent(hs, base.as_of)]
    recent.sort(key=lambda h: h.published_at, reverse=True)
    for h in recent[:_MAX_CLASSIFIED]:
        current = apply_llm_output(
            current, model(h.title), snapshot_id=base.snapshot_id, as_of=base.as_of
        )
        if any(
            r.reasons and r.reasons[-1].startswith("llm: invalid") for r in current.per_currency
        ):
            break  # one failure already costs every currency the penalty
    return current
