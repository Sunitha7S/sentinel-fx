"""Invariants of the running desk."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from sentinel.backtest import research
from sentinel.backtest.trades import CostModel
from sentinel.decision.graph import NODE_ORDER, run_graph
from sentinel.desk.agents import Situation, build_nodes
from sentinel.desk.ledger import fold
from sentinel.desk.service import DeskError, DeskService, replay
from sentinel.domain.agents import AgentStatus
from sentinel.domain.decision import RiskDecision, SignalCandidate
from sentinel.domain.rates import RateFix, RateHistory, fix_time
from sentinel.domain.system import SystemMode, TradingState
from sentinel.domain.types import Currency, DecisionId, Side
from sentinel.risk.kernel import RiskInputs, evaluate
from sentinel.store.audit_jsonl import JsonlAuditSink
from sentinel.strategy.detectors.daily import DETECTORS, Detector

from support import builders
from support.rates import Rig, history, quiet_calendar, quiet_news


def _always_long(closes: Any, a: int, b: int) -> Side:
    return Side.LONG


EAGER = Detector("eager", _always_long, 1, 2)
GOOD_EVIDENCE = {"families": {"x": {"oos_rs": [0.5] * 20}}}


@pytest.fixture(scope="module")
def rates() -> RateHistory:
    return history()


def _situation(h: RateHistory, i: int = -1, **changes: Any) -> Situation:
    i = i % len(h)
    while h.days[i].weekday() != 1:
        i -= 1
    at = fix_time(h.days[i])
    k = builders.Knobs(now=at)
    values: dict[str, Any] = {
        "history": h,
        "index": i,
        "costs": CostModel(),
        "policy_": builders.policy(),
        "active_sha": builders.policy().sha256,
        "system": builders.system_state(k),
        "account_": builders.account(k),
        "calendar_": quiet_calendar(at),
        "news_": quiet_news(at),
        "detectors": [EAGER],
        "approved_detectors": frozenset({EAGER.detector_id}),
        "evidence": GOOD_EVIDENCE,
        "drill": True,
    }
    return Situation(**(values | changes))


def _kernel(s: Situation, c: SignalCandidate) -> RiskDecision:
    return evaluate(
        RiskInputs(
            decision_id=DecisionId("d"),
            as_of=s.as_of,
            candidate=c,
            policy=s.policy(),
            active_policy_sha256=s.active_policy_sha256(),
            system=s.system_state(),
            account=s.account(),
            markets=s.markets(),
            calendar=s.calendar(),
            news=s.news(),
            instruments=s.instruments(),
            holidays=s.holidays(),
        )
    )


def _run(s: Situation, **replaced: Any) -> Any:
    nodes = build_nodes(s, lambda c: _kernel(s, c)) | replaced
    return run_graph(nodes, s.as_of)


def test_the_baseline_would_be_allowed_so_the_tests_below_mean_something(
    rates: RateHistory,
) -> None:
    verdicts = _run(_situation(rates))["verdicts"]
    assert len(verdicts) == 3
    assert sum(v.approved for v in verdicts) == 1  # one new trade per cycle


# ------------------------------------------------------------------ the graph


@pytest.mark.invariant("INV-GRAPH-01")
@pytest.mark.parametrize("node", NODE_ORDER)
@pytest.mark.parametrize("error", [RuntimeError("x"), TimeoutError(), KeyError("k")])
def test_any_failing_agent_blocks_everything(
    rates: RateHistory, node: str, error: Exception
) -> None:
    def fail(_: Any) -> Any:
        raise error

    out = _run(_situation(rates), **{node: fail})
    assert out["errors"]
    assert not any(v.approved or v.decision.approved for v in out["verdicts"])
    assert any(r.status is AgentStatus.FAILED for r in out["reports"])
    if NODE_ORDER.index(node) > NODE_ORDER.index("generate"):
        assert len(out["verdicts"]) == 3


@pytest.mark.invariant("INV-GRAPH-01")
def test_a_broken_orchestrator_yields_nothing(rates: RateHistory) -> None:
    out = run_graph({}, datetime(2026, 1, 6, tzinfo=fix_time(rates.days[0]).tzinfo))
    assert out["errors"]
    assert out["verdicts"] == ()


@pytest.mark.invariant("INV-GRAPH-01")
@pytest.mark.parametrize(
    "changes",
    [{"calendar_": None}, {"news_": None}, {"active_sha": "0" * 64}],
    ids=["calendar", "news", "policy"],
)
def test_missing_or_wrong_inputs_block(rates: RateHistory, changes: dict[str, Any]) -> None:
    out = _run(_situation(rates, **changes))
    assert out["verdicts"]
    assert not any(v.approved for v in out["verdicts"])


# ------------------------------------------------------------------ evidence


@pytest.mark.invariant("INV-EVIDENCE-01")
def test_an_unproven_or_too_long_trade_is_vetoed(rates: RateHistory) -> None:
    unproven = _run(_situation(rates, drill=False, approved_detectors=frozenset()))
    assert not any(v.approved for v in unproven["verdicts"])
    assert all(any("V-EDGE" in r for r in v.reasons) for v in unproven["verdicts"])
    proven = _run(_situation(rates, drill=False))
    assert not any(v.approved for v in proven["verdicts"])
    assert all(any("V-HOLD" in r for r in v.reasons) for v in proven["verdicts"])


@pytest.mark.invariant("INV-EVIDENCE-01")
def test_no_evidence_means_the_portfolio_agent_refuses(rates: RateHistory) -> None:
    out = _run(_situation(rates, evidence={}))
    assert not any(v.approved for v in out["verdicts"])


@pytest.mark.invariant("INV-EVIDENCE-01")
def test_exploratory_research_never_approves_a_detector(
    rates: RateHistory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        research, "_judge", lambda *a: ([research.Criterion("anything", True, "great")], [1.0] * 50)
    )
    result = research.run_research(rates)
    assert all(f["passed"] for f in result["families"].values())
    assert result["approved_detectors"] == []
    assert result["grade"] == "EXPLORATORY"


# ------------------------------------------------------------------ look-ahead


@pytest.mark.invariant("INV-LOOKAHEAD-01")
def test_the_future_cannot_change_the_past(rates: RateHistory) -> None:
    cut = 400
    changed = RateHistory(
        rates.source,
        tuple(
            f
            if i <= cut
            else RateFix(f.day, {c: v * Decimal("1.01") for c, v in f.per_euro.items()})
            for i, f in enumerate(rates.fixes)
        ),
    )
    for i in range(380, cut + 1, 5):
        a, b = _run(_situation(rates, i))["verdicts"], _run(_situation(changed, i))["verdicts"]
        assert a == b
    costs = CostModel()
    detector = DETECTORS[0]
    end = rates.days[cut]
    old, new = (
        [o for o in research.run_detector(h, detector, costs) if o.exit_day <= end]
        for h in (rates, changed)
    )
    assert old == new


@pytest.mark.invariant("INV-LOOKAHEAD-01")
def test_a_signal_never_sees_the_price_it_trades_at(rates: RateHistory) -> None:
    s = _situation(rates)
    assert list(s.closes_before("EUR_USD"))[-1] == rates.mids("EUR_USD")[s.index - 1]


# ------------------------------------------------------------------ state and the kill switch


@pytest.mark.invariant("INV-DESK-HALT")
def test_a_new_desk_is_halted_and_only_steps_open_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path).started()
    assert rig.desk.status()["trading_state"] == "HALTED"
    with pytest.raises(Exception, match="not a permitted"):
        rig.desk.change_state(TradingState.ACTIVE, identity="me", reason="skip a step")
    assert rig.desk.status()["trading_state"] == "HALTED"


def _activate(rig: Rig) -> None:
    for target in (TradingState.NO_NEW_TRADES, TradingState.ACTIVE):
        rig.desk.change_state(target, identity="me", reason="test")


@pytest.mark.invariant("INV-DESK-HALT")
def test_the_kill_switch_works_while_another_operation_holds_the_lock(tmp_path: Path) -> None:
    rig = Rig(tmp_path).started()
    _activate(rig)
    with rig.desk._operation():
        assert rig.desk.halt(identity="me", reason="stop") is False
        assert rig.desk._desk().state.trading_state is TradingState.HALTED
    desk = fold(JsonlAuditSink(tmp_path / "audit.jsonl"))
    assert desk is not None
    assert (desk.state.trading_state, desk.state.actor.identity) == (TradingState.HALTED, "me")
    assert rig.desk.status()["state_reason"] == "stop"


@pytest.mark.invariant("INV-DESK-HALT")
def test_a_bare_halt_file_halts(tmp_path: Path) -> None:
    rig = Rig(tmp_path).started()
    _activate(rig)
    (tmp_path / "HALT").write_bytes(b"")
    assert rig.desk.status()["trading_state"] == "HALTED"
    rig.desk.cycle()
    assert not (tmp_path / "HALT").exists()
    assert rig.desk.status()["trading_state"] == "HALTED"


@pytest.mark.invariant("INV-DESK-HALT")
def test_losing_streaks_and_shocks_halt_automatically(rates: RateHistory) -> None:
    last = rates.last
    shock = RateFix(
        last.day + timedelta(days=1 if last.day.weekday() < 4 else 3),
        {c: v * Decimal("1.11") for c, v in last.per_euro.items()},
    )
    desk = replay(
        RateHistory("s", (*rates.fixes, shock)), start=rates.days[-3], policy=builders.policy()
    )
    assert desk.state.trading_state is TradingState.HALTED
    assert "shock" in desk.state.reason


# ------------------------------------------------------------------ the record


@pytest.mark.invariant("INV-DESK-RECORD")
def test_tampering_or_truncation_stops_the_desk(tmp_path: Path) -> None:
    rig = Rig(tmp_path).started()
    _activate(rig)
    chain = tmp_path / "audit.jsonl"
    good = chain.read_text(encoding="utf-8")
    chain.write_text(good.replace('"10000"', '"99999"'), encoding="utf-8")
    with pytest.raises(DeskError, match="broken"):
        rig.desk.status()
    chain.write_text("".join(good.splitlines(keepends=True)[:-1]), encoding="utf-8")
    with pytest.raises(DeskError, match="head"):
        rig.desk.cycle()


@pytest.mark.invariant("INV-DESK-RECORD")
def test_a_torn_last_line_is_recoverable_and_nothing_else_is(tmp_path: Path) -> None:
    rig = Rig(tmp_path).started()
    chain = tmp_path / "audit.jsonl"
    whole = chain.read_bytes()
    chain.write_bytes(whole + b'{"seq": 2, "ha')
    with pytest.raises(DeskError):
        rig.desk.status()
    assert "set aside" in rig.desk.recover()
    assert chain.read_bytes() == whole
    assert "nothing" in rig.desk.recover()
    chain.write_bytes(whole.replace(b"10000", b"20000"))
    with pytest.raises(DeskError):
        rig.desk.recover()


@pytest.mark.invariant("INV-DESK-RECORD")
def test_the_desk_is_shadow_only_and_cannot_reach_a_broker(tmp_path: Path) -> None:
    rig = Rig(tmp_path).started()
    first = json.loads((tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert first["payload"]["mode"] == SystemMode.SHADOW.value
    with pytest.raises(DeskError, match="already open"):
        rig.desk.open()
    with pytest.raises(DeskError, match="another desk operation"), rig.desk._operation():
        DeskService(tmp_path, perception=rig.world).cycle()


def test_situation_replace_keeps_markets_point_in_time(rates: RateHistory) -> None:
    s = _situation(rates)
    earlier = replace(s, index=s.index - 5)
    assert earlier.markets_["EUR_USD"].as_of < s.markets_["EUR_USD"].as_of
    assert Currency.USD in rates.last.per_euro
