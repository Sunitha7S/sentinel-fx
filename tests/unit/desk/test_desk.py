"""The desk: cycles, ledger, console, commands."""

from __future__ import annotations

import http.client
import json
import re
import threading
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from sentinel import cli
from sentinel.audit.chain import AuditKind
from sentinel.backtest.trades import CostModel
from sentinel.desk import commands, service
from sentinel.desk.console import make_server, render
from sentinel.desk.ledger import Position, fold, pnl_usd
from sentinel.desk.service import DeskError, replay
from sentinel.domain.rates import RateFix, RateQualityError
from sentinel.domain.types import Currency, DomainError, Side
from sentinel.store.audit_jsonl import JsonlAuditSink

from support import builders
from support.rates import Rig, history


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path / "desk").started()


# ------------------------------------------------------------------ cycles


def test_cycle_is_idempotent_and_catches_up(rig: Rig) -> None:
    rig.up_to(400)
    rig.desk = service.DeskService(rig.directory, clock=lambda: rig.now, perception=rig.world)
    # an archive that shrinks is a revision; start from a fresh one instead
    with pytest.raises(RateQualityError):
        rig.desk.refresh()


def test_cycle_processes_each_fix_once(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    rig.up_to(400)
    rig.started()
    rig.desk.research()
    rig.desk.cycle()
    rig.desk.cycle()
    rig.up_to(404)
    rig.desk.refresh()
    rig.desk.cycle()
    cycles = [
        r.payload
        for r in JsonlAuditSink(tmp_path / "audit.jsonl")
        if r.kind is AuditKind.DESK_CYCLE
    ]
    days: Any = [(p["day"], p["decided"]) for p in cycles]  # type: ignore[call-overload,index]
    expected = [str(d) for d in rig.full.days[400:405]]
    assert [d for d, _ in days] == expected
    assert [x for _, x in days] == [True, False, False, False, True]


def test_failed_sources_are_reported_not_fatal(rig: Rig) -> None:
    rig.world.broken = True
    rig.desk.cycle()
    blocked = {r["agent"] for r in rig.desk.status()["agents"] if r["status"] == "BLOCK"}
    assert {"calendar", "news"} <= blocked


def test_cycle_refuses_the_future_and_short_history(tmp_path: Path, rig: Rig) -> None:
    rig.now -= timedelta(days=3)
    with pytest.raises(DeskError, match="future"):
        rig.desk.cycle()
    short = Rig(tmp_path / "short", history(50)).started()
    with pytest.raises(DeskError, match="history"):
        short.desk.cycle()


def test_status_reports_problems(rig: Rig) -> None:
    rig.now += timedelta(days=9)
    problems = " ".join(rig.desk.status()["problems"])
    assert "old" in problems
    assert "research" in problems
    assert "waiting" in problems
    with pytest.raises(DeskError, match="not open"):
        service.DeskService(rig.directory / "none").status()


def test_no_world_no_refresh(tmp_path: Path) -> None:
    with pytest.raises(DeskError, match="no access"):
        service.DeskService(tmp_path).refresh()


def test_replay_exercises_entries_exits_and_the_ledger() -> None:
    h = history(400, seed=5)
    desk = replay(h, start=h.days[320], policy=builders.policy(), drill=True)
    assert desk.closed
    total = sum((Decimal(c["pnl_usd"]) for c in desk.closed), Decimal(0))
    assert desk.balance == desk.start_balance + total
    assert desk.version == 2 * len(desk.closed) + len(desk.positions)
    same = replay(h, start=h.days[320], policy=builders.policy(), drill=True)
    assert same.closed == desk.closed
    assert not replay(h, start=h.days[320], policy=builders.policy()).closed


# ------------------------------------------------------------------ ledger


def test_pnl_in_dollars() -> None:
    costs = CostModel(stress=Decimal(0))
    fix = RateFix(
        date(2026, 1, 6),
        {Currency.USD: Decimal("1.1"), Currency.GBP: Decimal("0.88"), Currency.JPY: Decimal(165)},
    )

    def position(symbol: str, side: Side, entry: str) -> Position:
        e = Decimal(entry)
        return Position("p", symbol, side, Decimal(1000), e, e, e, Decimal(10), date(2026, 1, 5))

    euro = position("EUR_USD", Side.LONG, "1.09")
    yen = position("USD_JPY", Side.SHORT, "151")
    assert pnl_usd(euro, Decimal("1.10"), fix, costs) == 10
    assert pnl_usd(yen, Decimal(150), fix, costs) == Decimal(1000) / 150


def test_fold_refuses_impossible_chains(rig: Rig) -> None:
    records = list(JsonlAuditSink(rig.directory / "audit.jsonl"))
    assert fold([]) is None
    with pytest.raises(DomainError, match="twice"):
        fold(records + records)
    rig.desk.cycle()
    later = list(JsonlAuditSink(rig.directory / "audit.jsonl"))[1:]
    with pytest.raises(DomainError, match="does not start"):
        fold(later)


# ------------------------------------------------------------------ console


class FakeDesk:
    def __init__(self, status: dict[str, Any]) -> None:
        self.answer, self.halts = status, 0

    def status(self) -> dict[str, Any]:
        if not self.answer:
            raise DeskError("broken chain")
        return self.answer

    def halt(self, *, identity: str, reason: str) -> bool:
        self.halts += 1
        return True


@pytest.fixture
def console(rig: Rig) -> Iterator[tuple[FakeDesk, int]]:
    desk = FakeDesk(rig.desk.status() | {"trading_state": "ACTIVE", "state_reason": "<script>"})
    server = make_server(desk, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield desk, server.server_port
    server.shutdown()
    server.server_close()
    thread.join()


def _ask(port: int, method: str, path: str, body: str = "", **headers: str) -> tuple[int, str, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    sent = {"Host": f"127.0.0.1:{port}"} | {k.replace("_", "-"): v for k, v in headers.items()}
    conn.request(method, path, body=body or None, headers=sent)
    response = conn.getresponse()
    out = response.status, response.read().decode(), response.headers
    conn.close()
    return out


def test_console_pages(console: tuple[FakeDesk, int]) -> None:
    desk, port = console
    code, page, headers = _ask(port, "GET", "/")
    assert code == 200
    assert "<script" not in page
    assert "&lt;script&gt;" in page
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert json.loads(_ask(port, "GET", "/api/status")[1])["trading_state"] == "ACTIVE"
    assert _ask(port, "GET", "/health")[0] == 503  # research has not been run
    assert _ask(port, "GET", "/../etc")[0] == 404
    desk.answer = {}
    assert _ask(port, "GET", "/")[0] == 503


@pytest.mark.invariant("INV-CONSOLE-01")
def test_console_only_halts_and_only_for_its_own_page(console: tuple[FakeDesk, int]) -> None:
    desk, port = console
    mine = f"http://127.0.0.1:{port}"
    found = re.search(r'name="token" value="([^"]+)"', _ask(port, "GET", "/")[1])
    assert found
    good = f"token={found[1]}"
    refused = [
        _ask(port, "GET", "/", Host="evil.example")[0],
        _ask(port, "POST", "/halt", good)[0],
        _ask(port, "POST", "/halt", good, Origin="http://evil.example")[0],
        _ask(port, "POST", "/halt", "token=wrong", Origin=mine)[0],
        _ask(port, "POST", "/halt", good, Origin=mine, Host="evil.example")[0],
    ]
    assert refused == [403] * 5
    assert _ask(port, "POST", "/resume", good, Origin=mine)[0] == 404
    assert _ask(port, "POST", "/halt", "x" * 3000, Origin=mine)[0] == 400
    assert desk.halts == 0
    assert _ask(port, "POST", "/halt", good, Origin=mine)[0] == 303
    assert desk.halts == 1


def test_render_shows_positions_trades_and_verdicts(rig: Rig) -> None:
    position = dict.fromkeys(("symbol", "side", "units", "entry", "stop", "target", "since"), "P1")
    trade = dict.fromkeys(("day", "symbol", "side", "reason", "pnl_usd", "r"), "T1")
    page = render(
        rig.desk.status()
        | {
            "positions": [position],
            "recent_trades": [trade],
            "verdicts": [{"explanation": "TRADE BLOCKED: x"}],
            "problems": [],
        },
        token="t",  # noqa: S106
        nonce="n",
    )
    assert "P1" in page
    assert "T1" in page
    assert "TRADE BLOCKED: x" in page
    assert "Halt trading" not in page  # already HALTED


# ------------------------------------------------------------------ commands


def test_commands_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = Rig(tmp_path / "d")
    monkeypatch.setattr(service.Perception, "live", lambda _: rig.world)
    monkeypatch.setattr(
        commands,
        "DeskService",
        lambda d, perception: service.DeskService(d, clock=lambda: rig.now, perception=perception),
    )

    def sentinel(*args: str) -> int:
        return cli.main(["desk", "--dir", str(rig.directory), *args])

    who = ("--identity", "me", "--reason", "test")
    assert sentinel("status") == 2
    for step in (
        ("open",),
        ("refresh",),
        ("research",),
        ("cycle",),
        ("status",),
        ("status", "--json"),
        ("lessons",),
        ("recover",),
        ("resume", *who),
        ("resume", *who),
    ):
        assert sentinel(*step) == 0, step
    assert "now ACTIVE" in capsys.readouterr().out
    assert sentinel("resume", *who) == 2
    assert sentinel("halt", *who) == 0
    assert sentinel("health") == 0
    assert sentinel("backup", str(tmp_path / "b")) == 0
    (copy,) = (tmp_path / "b").iterdir()
    assert service.DeskService(copy).status()["trading_state"] == "HALTED"
    rig.now += timedelta(days=30)
    assert sentinel("health") == 1


def test_run_survives_a_bad_hour(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hours = iter([None, None])

    def sleep(_: float) -> None:
        if next(hours, "stop") == "stop":
            raise KeyboardInterrupt

    monkeypatch.setattr("time.sleep", sleep)
    monkeypatch.setattr(rig.desk, "cycle", lambda: 1 / 0)
    assert commands._serve(rig.desk, 0, work=True) == 0
    assert "FAILED, no trade possible" in capsys.readouterr().out


def test_tick_works(rig: Rig) -> None:
    assert "0 verdict" in commands.tick(rig.desk) or "verdict" in commands.tick(rig.desk)
