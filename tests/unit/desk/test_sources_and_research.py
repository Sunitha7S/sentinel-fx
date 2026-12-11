"""Reference rates, calendar, news, local classifier, research statistics, learning."""

from __future__ import annotations

import io
import json
import math
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from sentinel.backtest import statistics as st
from sentinel.backtest.research import run_research
from sentinel.backtest.trades import CostModel, build_candidate, check_exit, simulate
from sentinel.desk.service import SCHEDULE_PATH, Perception
from sentinel.domain.decision import Outcome, ShadowTradeRecord
from sentinel.domain.rates import RateFix, RateHistory, RateQualityError, fix_time
from sentinel.domain.snapshots import VolRegime
from sentinel.domain.types import Currency, DecisionId, DomainError, Side
from sentinel.indicators import daily
from sentinel.learning.review import drifting, lesson_report, segments
from sentinel.llm.local import ENDPOINT, LocalClassifier
from sentinel.perception.calendar import official
from sentinel.perception.news import feeds
from sentinel.perception.reference_rates import RateArchive, download, parse_csv
from sentinel.strategy.detectors.daily import DETECTORS, by_id

from support.rates import as_csv, history, weekdays

NOW = datetime(2026, 12, 11, 13, 15, tzinfo=UTC)
USD, EUR, GBP, JPY = Currency.USD, Currency.EUR, Currency.GBP, Currency.JPY


def _client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


# ------------------------------------------------------------------ rates


def _fix(day: date, usd: str = "1.1") -> RateFix:
    return RateFix(day, {USD: Decimal(usd), GBP: Decimal("0.88"), JPY: Decimal(165)})


def test_rate_history_refuses_bad_data() -> None:
    a, b = weekdays(2)
    good = RateHistory("s", (_fix(a), _fix(b)))
    assert good.last.mid("GBP_USD") == Decimal("1.25")
    bad: list[Any] = [
        lambda: RateHistory(" ", (_fix(a),)),
        lambda: RateHistory("s", ()),
        lambda: RateHistory("s", (_fix(b), _fix(a))),
        lambda: RateHistory("s", (_fix(a), _fix(a + timedelta(days=9)))),
        lambda: RateHistory("s", (_fix(a), _fix(b, "1.4"))),
        lambda: _fix(a, "-1"),
        lambda: _fix(date(2026, 12, 12)),
        lambda: RateFix(a, {USD: Decimal(1)}),
    ]
    for make in bad:
        with pytest.raises(RateQualityError):
            make()
    with pytest.raises(DomainError):
        good.mids("AUD_USD")
    with pytest.raises(DomainError):
        good.last.mid("AUD_USD")


def test_fix_time_follows_daylight_saving() -> None:
    assert fix_time(date(2026, 1, 5)).hour == 13
    assert fix_time(date(2026, 7, 6)).hour == 12


def test_archive_seals_verifies_and_refuses_revisions(tmp_path: Path) -> None:
    h = history(30)
    archive = RateArchive(tmp_path)
    with pytest.raises(RateQualityError, match="no usable"):
        archive.load()
    archive.save(as_csv(h), fetched_at=NOW)
    assert archive.load().sha256 == archive.save(as_csv(h), fetched_at=NOW).sha256
    changed = as_csv(RateHistory("s", (*h.fixes[:-1], _fix(h.last.day, "1.12"))))
    with pytest.raises(RateQualityError, match="changed"):
        archive.save(changed, fetched_at=NOW)
    archive.save(changed, fetched_at=NOW, accept_revision=True)
    sha = json.loads((tmp_path / "manifest.json").read_text())["sha256"]
    (tmp_path / f"{sha}.csv").write_bytes(as_csv(h))
    with pytest.raises(RateQualityError, match="hash"):
        archive.load()


def test_download_unpacks_the_official_file() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("eurofxref-hist.csv", as_csv(history(3)))
    assert len(
        parse_csv(download(_client(lambda _: httpx.Response(200, content=buffer.getvalue()))))
    )
    with pytest.raises(RateQualityError):
        download(_client(lambda _: httpx.Response(200, content=b"nope")))
    for raw in (b"Date,USD,JPY,GBP\n2026-01-05,N/A,1,1", b"x,y\n1,2", b"\xff"):
        with pytest.raises(RateQualityError):
            parse_csv(raw)


# ------------------------------------------------------------------ calendar

FED = "<h4>2026 FOMC Meetings</h4><p>December</p><p>8-9*</p><h4>2027 FOMC Meetings</h4>"
FED += "<p>January</p><p>26-27</p><p>March</p><p>16-17*</p><p>Apr/May</p><p>30-1</p>"
ECB = "<dt>17/12/2026</dt><dd>Governing Council of the ECB: monetary policy meeting (Day 2)</dd>"
BOE = "<h2>2026 confirmed dates</h2><td>Thursday&nbsp;17 December</td>"
BOJ = "<p>Table : 2026</p><td>Dec. 17\n (Thurs.), 18 (Fri.)</td><td>Jan. 27 (Wed.), 2027</td>"
PAGES = dict(zip(official.PAGES.values(), (FED, ECB, BOE, BOJ), strict=True))


def test_official_calendars_are_parsed_and_cross_checked() -> None:
    client = _client(lambda r: httpx.Response(200, text=PAGES[str(r.url)]))
    pages = official.fetch_pages(client)
    expected = {date(2026, 12, 9), date(2027, 1, 27), date(2027, 3, 17), date(2027, 5, 1)}
    assert pages[USD] == frozenset(expected)
    assert pages[JPY] == frozenset({date(2026, 12, 18)})
    schedule = official.load_schedule(SCHEDULE_PATH)
    ok = official.snapshot(schedule, pages, as_of=NOW)
    assert ok.source_agreement, ok.discrepancies
    wrong = official.snapshot(schedule, pages | {GBP: frozenset({date(2026, 12, 16)})}, as_of=NOW)
    assert not wrong.source_agreement
    late = official.snapshot(schedule, pages, as_of=NOW + timedelta(days=200))
    assert not late.source_agreement
    down = official.fetch_pages(_client(lambda _: httpx.Response(403)))
    assert not official.snapshot(schedule, down, as_of=NOW).source_agreement


def test_a_bad_schedule_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "s.yaml"
    for text in ("covered_through: soon\nevents: {}", "[]", "events: {}"):
        path.write_text(text)
        with pytest.raises(DomainError):
            official.load_schedule(path)


# ------------------------------------------------------------------ news


def _feed(*titles: str, when: str = "Fri, 11 Dec 2026 10:00:00 Z") -> bytes:
    items = "".join(f"<item><title>{t}</title><pubDate>{when}</pubDate></item>" for t in titles)
    return f"<rss><channel><item/>{items}</channel></rss>".encode()


def test_feeds_are_parsed_strictly() -> None:
    (headline,) = feeds.parse_feed(USD, _feed("A  b"))
    assert (headline.title, headline.published_at.hour) == ("A b", 10)
    bad = [b"<!DOCTYPE x><rss/>", b"not xml", b"<rss/>", b"x" * 2_000_001]
    bad.append(_feed("x", when="Fri, 11 Dec 2026 10:00:00 -0000"))
    for raw in bad:
        with pytest.raises(ValueError, match=r"."):
            feeds.parse_feed(USD, raw)


def test_tripwires_attention_and_point_in_time() -> None:
    def respond(r: httpx.Request) -> httpx.Response:
        if "ecb" in str(r.url):
            return httpx.Response(500)
        title = "Emergency liquidity facility" if "federal" in str(r.url) else "Bank Rate held"
        return httpx.Response(200, content=_feed(title))

    found = feeds.fetch_headlines(_client(respond))
    risks = {r.currency: r for r in feeds.assess(found, as_of=NOW).per_currency}
    assert risks[USD].tripwire_active
    assert EUR not in risks
    assert risks[GBP].score > 0
    earlier = feeds.assess(found, as_of=NOW - timedelta(hours=6))
    assert not any(r.tripwire_active or r.score for r in earlier.per_currency)


@pytest.mark.parametrize("reply", [None, "junk", '{"severity": 3}'])
def test_a_broken_classifier_only_adds_risk(reply: object) -> None:
    headlines = {USD: feeds.parse_feed(USD, _feed("Routine", "Another"))}
    base = feeds.assess(headlines, as_of=NOW)
    after = feeds.classify(base, headlines, lambda _: reply)
    assert after.per_currency[0].score > base.per_currency[0].score


def test_local_classifier_stays_on_this_machine() -> None:
    seen = []

    def respond(r: httpx.Request) -> httpx.Response:
        seen.append(str(r.url))
        return httpx.Response(200, json={"response": "{}"})

    assert LocalClassifier("m", client=_client(respond))("h") == "{}"
    assert seen == [ENDPOINT]
    assert ENDPOINT.startswith("http://127.0.0.1:")
    assert LocalClassifier("m", client=_client(lambda _: httpx.Response(500)))("h") is None


def test_live_perception_reads_every_source() -> None:
    def respond(r: httpx.Request) -> httpx.Response:
        url = str(r.url)
        if url in PAGES:
            return httpx.Response(200, text=PAGES[url])
        return httpx.Response(200, content=_feed("Routine"))

    p = Perception(_client(respond), model=lambda _: None)
    assert p.calendar(NOW).source_agreement
    assert len(p.news(NOW).per_currency) == 4
    assert Perception.live("m").model is not None


# ------------------------------------------------------------------ research


def test_exits_are_pessimistic() -> None:
    costs = CostModel()
    base: dict[str, Any] = {
        "symbol": "EUR_USD",
        "side": Side.LONG,
        "stop_loss": Decimal("1.09"),
        "take_profit": Decimal("1.12"),
        "fixes_held": 1,
        "costs": costs,
    }
    stop = check_exit(mid=Decimal("1.05"), **base)
    assert stop is not None
    assert stop.price < Decimal("1.05")
    target = check_exit(mid=Decimal("1.20"), **base)
    assert target is not None
    assert target.price == Decimal("1.12")
    assert check_exit(mid=Decimal("1.10"), **base) is None
    late = check_exit(mid=Decimal("1.10"), **(base | {"fixes_held": 10}))
    assert late is not None
    assert late.reason == "TIME"


def test_research_is_deterministic_and_finds_no_edge_in_noise() -> None:
    h = history(500)
    a = run_research(h)
    assert a == run_research(h)
    assert not any(f["passed"] for f in a["families"].values())
    assert a["n_variants_tested"] == len(DETECTORS) == 8
    with pytest.raises(KeyError):
        by_id("nope")


def test_statistics() -> None:
    rng = [0.5, -0.3] * 30
    s = st.summarise(rng)
    assert s.ci_low < s.expectancy < s.ci_high
    assert st.summarise([]).n == 0
    assert st.max_drawdown([1, -2, 1, -2]) == 3
    assert st.deflated_sharpe([0.1] * 5, trial_sharpes=[0.1]) == 0
    alone = st.deflated_sharpe(rng, trial_sharpes=[0.1])
    many = st.deflated_sharpe(rng, trial_sharpes=[-0.3, 0.0, 0.1, 0.4])
    assert 0 < many < alone < 1
    assert st.probability_of_ruin([], risk_fraction=0.01) == 1.0
    assert st.probability_of_ruin([-1.0] * 20, risk_fraction=0.01, paths=50) == 1.0
    assert st.probability_of_ruin([1.0] * 20, risk_fraction=0.01, paths=50) == 0.0
    assert st.bootstrap_ci([1.0]) == (-math.inf, math.inf)


def test_indicators_need_enough_data() -> None:
    few = [Decimal(1)] * 5
    assert daily.sma(few, 10) is None
    assert daily.atr_h1(few) is None
    assert daily.regime(few) is None
    assert daily.shock_multiple(few) is None
    calm = [Decimal(100) + Decimal(i % 2) / 100 for i in range(300)]
    wild = [*calm, *(Decimal(100) + (i % 2) * 5 for i in range(6))]
    assert daily.regime(wild) is VolRegime.EXTREME
    shock = daily.shock_multiple([*calm, Decimal(110)])
    assert shock is not None
    assert shock > 8


# ------------------------------------------------------------------ learning


def _records(h: RateHistory, n: int) -> list[ShadowTradeRecord]:
    out = []
    for i in range(310, 310 + n):
        mid = h.mids("EUR_USD")[i]
        c = build_candidate(
            symbol="EUR_USD",
            side=Side.LONG,
            detector="d",
            closes=h.mids("EUR_USD")[:i],
            mid=mid,
            day=h.days[i],
            costs=CostModel(),
        )
        assert c is not None
        out.append(
            ShadowTradeRecord(
                candidate_id=c.candidate_id,
                symbol=c.symbol,
                side=c.side,
                detector=c.detector,
                entry=c.entry,
                stop_loss=c.stop_loss,
                take_profit=c.take_profit,
                created_at=c.created_at,
                expires_at=c.expires_at,
                decision_id=DecisionId("x"),
                decision_outcome=Outcome.BLOCKED,
                blocking_rules=("R-SYS-01",),
                snapshot_digest=None,
                policy_sha256="0" * 64,
            )
        )
    return out


def test_segments_shrink_and_drift_alarms() -> None:
    small, big = segments({"a": [2.0, 2.0], "b": [0.0] * 100})
    assert small.shrunk_r < small.mean_r / 2
    assert big.n == 100
    assert segments({}) == []
    assert drifting([-1.0] * 20)
    assert not drifting([0.1] * 100)


def test_simulate_is_none_while_open() -> None:
    h = history(320)
    c = build_candidate(
        symbol="EUR_USD",
        side=Side.LONG,
        detector="d",
        closes=h.mids("EUR_USD")[:-1],
        mid=h.last.mid("EUR_USD"),
        day=h.last.day,
        costs=CostModel(),
    )
    assert c is not None
    assert simulate(h, c, len(h) - 1, CostModel()) is None


def test_lessons_resolve_blocked_trades_and_only_propose() -> None:
    h = history(420)
    report = lesson_report(_records(h, 60), h)
    assert report["candidates_recorded"] == 60
    assert report["candidates_resolved"] == 60
    (segment,) = report["segments"]["sole_blocking_rule"]
    assert segment["name"] == "R-SYS-01"
    assert all("nothing has been changed" in p["status"] for p in report["proposals"])
    assert lesson_report([], h)["candidates_resolved"] == 0
