"""The ten agents of docs/01, as nodes of the decision graph.

=====  ==================  =========================================  =================
 #     agent               does                                       authority
=====  ==================  =========================================  =================
 1     market_observer     prices, volatility, shocks                 informs; can halt
 2     calendar            scheduled events, two sources              informs; blocks
 3     news                central-bank feeds, tripwires              informs; blocks
 4     session             is this a sensible time to trade           informs
 5     signal              runs the detectors                         proposes only
 6     critic              argues against every proposal              veto
 7     risk                the deterministic kernel                   veto, final
 8     learning            measures outcomes (``learning.review``)    none
 9     portfolio           ruin probability, concentration            veto
10     execution           approvals, re-check, paper fill            acts last
=====  ==================  =========================================  =================

An agent can make the system more cautious. None can make it less so.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from sentinel.backtest.research import LOOKBACK
from sentinel.backtest.statistics import probability_of_ruin
from sentinel.backtest.trades import CostModel, build_candidate, quote
from sentinel.decision.graph import CycleState, Node
from sentinel.domain.agents import AgentReport, AgentStatus, Confidence, Critique, Verdict
from sentinel.domain.decision import RiskDecision, SignalCandidate
from sentinel.domain.instrument import DEFAULT_INSTRUMENTS, Instrument
from sentinel.domain.rates import PAIRS, RateHistory, fix_time
from sentinel.domain.snapshots import (
    AccountSnapshot,
    CalendarSnapshot,
    MarketSnapshot,
    NewsRiskSnapshot,
    VolRegime,
)
from sentinel.domain.system import SystemState
from sentinel.domain.types import Side, SnapshotId
from sentinel.explain.canonical import blocking_reasons, explain
from sentinel.indicators.daily import atr_d1, atr_h1, regime, shock_multiple, sma
from sentinel.risk.policy import RiskPolicy
from sentinel.strategy.detectors.daily import Detector

__all__ = ["SHOCK_HALT", "Situation", "build_nodes", "market_snapshots"]

SHOCK_HALT: Final = Decimal(8)
"""A move this many times the usual one trips the circuit breaker and halts the desk."""
RUIN_LIMIT: Final = 0.05
_TREND: Final = 200


def market_snapshots(history: RateHistory, i: int, costs: CostModel) -> dict[str, MarketSnapshot]:
    """Market state at fix ``i``. Volatility comes only from fixes before it."""
    out = {}
    fix = history.fixes[i]
    at = fix_time(fix.day)
    for symbol in PAIRS:
        seen = history.mids(symbol)[max(0, i - LOOKBACK) : i + 1]
        hourly, daily, vol = atr_h1(seen[:-1]), atr_d1(seen[:-1]), regime(seen)
        shock = shock_multiple(seen)
        if hourly is None or daily is None or vol is None or shock is None:
            continue  # too little history: the kernel blocks on the missing market
        bid, ask = quote(seen[-1], symbol, costs)
        out[symbol] = MarketSnapshot(
            snapshot_id=SnapshotId(f"market:{symbol}:{fix.day}"),
            symbol=symbol,
            as_of=at,
            last_tick_at=at,
            bid=bid,
            ask=ask,
            atr_h1=hourly,
            atr_d1=daily,
            session_median_spread=costs.spread(symbol),
            regime=vol,
            circuit_breaker_active=shock >= SHOCK_HALT,
        )
    return out


@dataclass
class Situation:
    """What the agents see in one cycle. Also serves the risk gate as its snapshot provider."""

    history: RateHistory
    index: int
    costs: CostModel
    policy_: RiskPolicy
    active_sha: str
    system: SystemState
    account_: AccountSnapshot
    calendar_: CalendarSnapshot | None
    news_: NewsRiskSnapshot | None
    detectors: Sequence[Detector]
    approved_detectors: frozenset[str]
    evidence: Mapping[str, Any] = field(default_factory=dict)
    drill: bool = False
    """Replay only: lift the critic's vetoes to exercise the machinery behind them."""
    markets_: Mapping[str, MarketSnapshot] = field(init=False)

    def __post_init__(self) -> None:
        self.markets_ = market_snapshots(self.history, self.index, self.costs)

    @property
    def day(self) -> date:
        return self.history.days[self.index]

    @property
    def as_of(self) -> datetime:
        return fix_time(self.day)

    def closes_before(self, symbol: str) -> Sequence[Decimal]:
        return self.history.mids(symbol)[max(0, self.index - LOOKBACK) : self.index]

    # ---- SnapshotProvider

    def policy(self) -> RiskPolicy | None:
        return self.policy_

    def active_policy_sha256(self) -> str | None:
        return self.active_sha

    def system_state(self) -> SystemState | None:
        return self.system

    def account(self) -> AccountSnapshot | None:
        return self.account_

    def markets(self) -> Mapping[str, MarketSnapshot]:
        return self.markets_

    def calendar(self) -> CalendarSnapshot | None:
        return self.calendar_

    def news(self) -> NewsRiskSnapshot | None:
        return self.news_

    def instruments(self) -> Mapping[str, Instrument]:
        return {s: DEFAULT_INSTRUMENTS[s] for s in PAIRS}

    def holidays(self) -> frozenset[date]:
        year = self.day.year
        return frozenset({date(year, 1, 1), date(year, 12, 25), date(year, 12, 26)})


# ----------------------------------------------------------------------------- perception


def _market_observer(s: Situation) -> AgentReport:
    tripped = [m.symbol for m in s.markets_.values() if m.circuit_breaker_active]
    wild = [m.symbol for m in s.markets_.values() if m.regime is VolRegime.EXTREME]
    missing = [p for p in PAIRS if p not in s.markets_]
    text = "; ".join(f"{m.symbol} {m.mid:f} {m.regime}" for m in s.markets_.values())
    if tripped or wild or missing:
        return AgentReport(
            "market_observer",
            AgentStatus.BLOCK,
            f"{text}. Shock: {tripped}, extreme: {wild}, no data: {missing}",
        )
    return AgentReport("market_observer", AgentStatus.OK, text)


def _calendar(s: Situation) -> AgentReport:
    c = s.calendar_
    if c is None:
        return AgentReport("calendar", AgentStatus.BLOCK, "no calendar")
    if not c.source_agreement:
        return AgentReport("calendar", AgentStatus.BLOCK, "; ".join(c.discrepancies))
    ahead = [e for e in c.events if 0 <= (e.scheduled_at - s.as_of).days < 7]
    text = "; ".join(f"{e.currency} {e.title} {e.scheduled_at:%a %d %b %H:%M}Z" for e in ahead)
    status = AgentStatus.CAUTION if ahead else AgentStatus.OK
    return AgentReport("calendar", status, text or "no major event within a week")


def _news(s: Situation) -> AgentReport:
    n = s.news_
    if n is None:
        return AgentReport("news", AgentStatus.BLOCK, "no news assessment")
    tripped = [str(r.currency) for r in n.per_currency if r.tripwire_active]
    reasons = "; ".join(f"{r.currency}: {x}" for r in n.per_currency for x in r.reasons)
    if tripped:
        return AgentReport("news", AgentStatus.BLOCK, f"tripwire {tripped}. {reasons}")
    covered = ", ".join(str(r.currency) for r in n.per_currency)
    status = AgentStatus.CAUTION if reasons else AgentStatus.OK
    return AgentReport("news", status, reasons or f"quiet; covering {covered}")


def _session(s: Situation) -> AgentReport:
    holiday = s.day in s.holidays()
    text = f"decision time is the {s.day:%A %d %B %Y} fix, {s.as_of:%H:%M} UTC"
    return AgentReport(
        "session",
        AgentStatus.BLOCK if holiday else AgentStatus.OK,
        text + (" (holiday)" if holiday else ""),
    )


# ----------------------------------------------------------------------------- opinion


def _signals(s: Situation) -> tuple[SignalCandidate, ...]:
    found = []
    for detector in s.detectors:
        for symbol in PAIRS:
            closes = s.closes_before(symbol)
            side = detector.find(closes)
            if side is None:
                continue
            c = build_candidate(
                symbol=symbol,
                side=side,
                detector=detector.detector_id,
                closes=closes,
                mid=s.history.mids(symbol)[s.index],
                day=s.day,
                costs=s.costs,
            )
            if c is not None:
                found.append(c)
    return tuple(found)


def _critique(s: Situation, c: SignalCandidate) -> Critique:
    objections = []
    proven = c.detector in s.approved_detectors
    if not proven:
        objections.append(
            "V-EDGE: this detector has not passed the out-of-sample research bar (docs/06 2.2)"
        )
    too_long = c.expected_hold > s.policy_.max_hold_horizon
    if too_long:
        objections.append(
            f"V-HOLD: may be held {c.expected_hold.days} days, but the policy only looks "
            f"{s.policy_.max_hold_horizon} ahead for event risk"
        )
    closes = s.closes_before(c.symbol)
    trend = sma(closes, _TREND)
    against = trend is not None and (closes[-1] - trend) * c.side.sign < 0
    if against:
        objections.append("goes against the 200-day trend")
    market = s.markets_.get(c.symbol)
    if market is None or market.regime in (VolRegime.ELEVATED, VolRegime.EXTREME):
        objections.append("volatility is unusually high")
    rival = [
        p for p in s.account_.open_positions if _shares_bet(p.symbol, p.side, c.symbol, c.side)
    ]
    if rival:
        objections.append(f"repeats the dollar bet of {len(rival)} open position(s)")
    confidence = Confidence.NONE
    if proven:
        confidence = Confidence.LOW if objections else Confidence.MEDIUM
    passed = s.drill or (proven and not too_long)
    return Critique(passed, confidence, tuple(objections))


def _shares_bet(a: str, a_side: Side, b: str, b_side: Side) -> bool:
    def dollar(symbol: str, side: Side) -> int:
        return side.sign if symbol.startswith("USD") else -side.sign

    return dollar(a, a_side) == dollar(b, b_side)


def ruin(s: Situation) -> float:
    rs = [float(r) for f in s.evidence.get("families", {}).values() for r in f.get("oos_rs", ())]
    return probability_of_ruin(
        rs, risk_fraction=float(s.policy_.risk_per_trade.fraction), paths=1000
    )


# ----------------------------------------------------------------------------- nodes


def build_nodes(s: Situation, decide: Callable[[SignalCandidate], RiskDecision]) -> dict[str, Node]:
    def perceive(_: CycleState) -> CycleState:
        return {"reports": [_market_observer(s), _calendar(s), _news(s), _session(s)]}

    def generate(_: CycleState) -> CycleState:
        found = _signals(s)
        text = "; ".join(f"{c.side} {c.symbol} ({c.detector})" for c in found)
        report = AgentReport("signal", AgentStatus.OK, text or "no setup today")
        return {"candidates": found, "reports": [report]}

    def critique(state: CycleState) -> CycleState:
        opinions = {c.candidate_id: _critique(s, c) for c in state["candidates"]}
        vetoed = sum(1 for o in opinions.values() if not o.passed)
        return {
            "critiques": opinions,
            "reports": [
                AgentReport(
                    "critic",
                    AgentStatus.BLOCK if vetoed else AgentStatus.OK,
                    f"vetoed {vetoed} of {len(opinions)} proposals",
                )
            ],
        }

    def risk(state: CycleState) -> CycleState:
        decisions = {c.candidate_id: decide(c) for c in state["candidates"]}
        refused = sum(1 for d in decisions.values() if not d.approved)
        return {
            "decisions": decisions,
            "reports": [
                AgentReport(
                    "risk",
                    AgentStatus.BLOCK if refused else AgentStatus.OK,
                    f"kernel blocked {refused} of {len(decisions)} proposals "
                    f"(trading state {s.system.trading_state})",
                )
            ],
        }

    def portfolio(state: CycleState) -> CycleState:
        if not state["candidates"]:
            text = f"{len(s.account_.open_positions)} open position(s), nothing proposed"
            return {
                "objections": {},
                "reports": [AgentReport("portfolio", AgentStatus.OK, text)],
            }
        p = ruin(s)
        bad = p >= RUIN_LIMIT
        text = f"chance of a 10% drawdown within 100 trades: {p:.0%}"
        objections = {
            c.candidate_id: (f"P-RUIN: {text}",) if bad else () for c in state["candidates"]
        }
        status = AgentStatus.BLOCK if bad else AgentStatus.OK
        return {"objections": objections, "reports": [AgentReport("portfolio", status, text)]}

    def select(state: CycleState) -> CycleState:
        verdicts: list[Verdict] = []
        taken = False
        for c in sorted(state["candidates"], key=lambda c: c.candidate_id):
            critic, decision = (
                state["critiques"][c.candidate_id],
                state["decisions"][c.candidate_id],
            )
            reasons = [*blocking_reasons(decision), *state["objections"][c.candidate_id]]
            if not critic.passed:
                reasons += [o for o in critic.objections if o.startswith("V-")]
            clean = decision.approved and critic.passed and not state["objections"][c.candidate_id]
            if clean and taken:
                reasons.append("R-AGG-01: one new trade per cycle")
            approved = clean and not taken
            taken = taken or approved
            verdicts.append(
                Verdict(
                    candidate=c,
                    decision=decision,
                    approved=approved,
                    confidence=critic.confidence,
                    reasons=tuple(reasons),
                    explanation=explain(
                        c,
                        approved=approved,
                        confidence=critic.confidence,
                        reasons=reasons,
                        uncertainty=[
                            *(o for o in critic.objections if not o.startswith("V-")),
                            "prices are daily reference fixes; spread and volatility are modelled",
                        ],
                    ),
                )
            )
        return {"verdicts": tuple(verdicts)}

    return {
        "perceive": perceive,
        "generate": generate,
        "critique": critique,
        "risk": risk,
        "portfolio": portfolio,
        "select": select,
    }
