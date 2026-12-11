"""Running the desk: open, refresh, one cycle per fix, halt, resume, replay.

Every operation takes the desk lock, reloads and re-verifies the chain, acts, and lets go.
Nothing is kept in memory between operations, so a crash loses at most the one in progress.
"""

from __future__ import annotations

import contextlib
import json
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any, Final

import httpx

from sentinel.audit.chain import (
    AuditChainError,
    AuditKind,
    AuditLog,
    AuditSink,
    InMemoryAuditSink,
)
from sentinel.backtest.research import run_research
from sentinel.backtest.trades import WARMUP, CostModel, check_exit
from sentinel.config.policy_loader import load_policy
from sentinel.config.settings import DEFAULT_CONFIG_DIR
from sentinel.decision.graph import run_graph
from sentinel.decision.risk_gate import RiskGate, ShadowSink
from sentinel.decision.state_service import AuditedStateMachine
from sentinel.desk.agents import Situation, build_nodes
from sentinel.desk.ledger import STREAK_HALT, Desk, fold, pnl_usd
from sentinel.domain.agents import AgentReport, AgentStatus, Verdict
from sentinel.domain.decision import Authority, ShadowTradeRecord
from sentinel.domain.rates import PAIRS, RateHistory, fix_time
from sentinel.domain.snapshots import CalendarSnapshot, CurrencyNewsRisk, NewsRiskSnapshot
from sentinel.domain.system import Actor, ActorKind, SystemMode, SystemState, TradingState
from sentinel.domain.types import Currency, DecisionId, DomainError, SnapshotId
from sentinel.learning.review import lesson_report
from sentinel.llm.local import LocalClassifier
from sentinel.perception.calendar import official
from sentinel.perception.news import feeds as news_feeds
from sentinel.perception.reference_rates import RateArchive, atomic_write, download
from sentinel.risk.approvals import issue_approvals
from sentinel.risk.kernel import RiskInputs
from sentinel.risk.policy import RiskPolicy
from sentinel.risk.recheck import recheck_before_execution
from sentinel.store.audit_jsonl import JsonlAuditSink
from sentinel.store.shadow_jsonl import JsonlShadowStore
from sentinel.strategy.detectors.daily import DETECTORS, Detector, by_id

__all__ = ["DeskError", "DeskService", "Perception", "replay"]

START_BALANCE: Final = Decimal(10_000)
ENTRY_WINDOW: Final = timedelta(hours=24)
"""A fix older than this only marks the book; it can no longer open a trade."""
SMALL_SAMPLE: Final = 30
POLICY_PATH: Final = DEFAULT_CONFIG_DIR / "rulesets" / "rs_v1.yaml"
SCHEDULE_PATH: Final = DEFAULT_CONFIG_DIR / "known_schedules" / "official.yaml"

type Clock = Callable[[], datetime]


class DeskError(RuntimeError):
    """The desk refuses to operate. The message says why."""


def utc_now() -> datetime:
    return datetime.now(UTC)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """An operating-system lock: released even if the process dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as fh:
        fh.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt  # noqa: PLC0415

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl  # noqa: PLC0415

                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise DeskError("another desk operation is running; try again") from exc
        yield


@dataclass(frozen=True)
class Perception:
    """Reads the outside world. Replaced by a fake in tests."""

    client: httpx.Client
    model: Callable[[str], object] | None = None

    @classmethod
    def live(cls, model_name: str | None) -> Perception:
        client = httpx.Client(
            timeout=30, follow_redirects=True, headers={"User-Agent": "sentinel-fx"}
        )
        return cls(client, LocalClassifier(model_name) if model_name else None)

    def rates(self) -> bytes:
        return download(self.client)

    def calendar(self, as_of: datetime) -> CalendarSnapshot:
        schedule = official.load_schedule(SCHEDULE_PATH)
        return official.snapshot(schedule, official.fetch_pages(self.client), as_of=as_of)

    def news(self, as_of: datetime) -> NewsRiskSnapshot:
        headlines = news_feeds.fetch_headlines(self.client)
        base = news_feeds.assess(headlines, as_of=as_of)
        if self.model is None:
            return base
        return news_feeds.classify(base, headlines, self.model)


# ----------------------------------------------------------------------------- one cycle


def _inputs(s: Situation) -> RiskInputs:
    return RiskInputs(
        decision_id=DecisionId("recheck"),
        as_of=s.as_of,
        candidate=None,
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


class Cycle:
    """Processes one fix: exits first, then at most one entry, then the mark."""

    def __init__(
        self,
        *,
        sink: AuditSink,
        shadow: ShadowSink,
        clock: Clock,
        policy: RiskPolicy,
        reload: Callable[[], Desk],
        costs: CostModel | None = None,
    ) -> None:
        self._audit = AuditLog(sink, clock=clock)
        self._shadow, self._clock, self._policy = shadow, clock, policy
        self._reload, self._costs = reload, costs or CostModel()

    def run(
        self,
        history: RateHistory,
        index: int,
        *,
        calendar: CalendarSnapshot | None,
        news: NewsRiskSnapshot | None,
        detectors: Sequence[Detector],
        evidence: Mapping[str, Any],
        decide: bool,
        drill: bool = False,
    ) -> tuple[Verdict, ...]:
        fix = history.fixes[index]
        self._exits(history, index)
        desk = self._reload()
        verdicts: tuple[Verdict, ...] = ()
        reports: list[AgentReport] = []
        if decide and fix.day not in desk.entry_days:
            situation = Situation(
                history=history,
                index=index,
                costs=self._costs,
                policy_=self._policy,
                active_sha=desk.policy_sha256,
                system=desk.state,
                account_=desk.account(fix, self._costs, reconciled=True),
                calendar_=calendar,
                news_=news,
                detectors=detectors,
                approved_detectors=desk.approved_detectors,
                evidence=evidence,
                drill=drill,
            )
            gate = RiskGate(
                provider=situation,
                audit=self._audit,
                shadow=self._shadow,
                clock=lambda: situation.as_of,
            )
            result = run_graph(
                build_nodes(
                    situation,
                    lambda c: gate.decide(c, DecisionId(f"dec:{c.candidate_id}")),
                ),
                situation.as_of,
            )
            verdicts = result.get("verdicts", ())
            reports = list(result.get("reports", []))
            failed = bool(result.get("errors"))
            chosen = next((v for v in verdicts if v.approved), None)
            if chosen is not None and not failed:
                reports.append(self._enter(chosen, situation))
            else:
                reports.append(AgentReport("execution", AgentStatus.OK, "no paper order"))
            self._guard(situation, desk)
        self._close(history, index, verdicts, reports, decided=decide)
        return verdicts

    def _exits(self, history: RateHistory, index: int) -> None:
        fix = history.fixes[index]
        for p in list(self._reload().positions.values()):
            if fix.day <= p.day:
                continue
            done = check_exit(
                symbol=p.symbol,
                side=p.side,
                stop_loss=p.stop_loss,
                take_profit=p.take_profit,
                mid=fix.mid(p.symbol),
                fixes_held=index - history.days.index(p.day),
                costs=self._costs,
            )
            if done is None:
                continue
            # Whole cents, rounded against the account.
            exact = pnl_usd(p, done.price, fix, self._costs)
            pnl = exact.quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
            self._audit.record(
                AuditKind.PAPER_EXIT,
                p.position_id,
                {
                    "position_id": p.position_id,
                    "symbol": p.symbol,
                    "side": p.side,
                    "day": fix.day,
                    "entry_day": p.day,
                    "price": done.price,
                    "reason": done.reason,
                    "pnl_usd": pnl,
                    "r": (pnl / p.risk_usd).quantize(Decimal("0.0001")),
                },
            )

    def _enter(self, verdict: Verdict, before: Situation) -> AgentReport:
        """The execution agent: approvals, then a full re-check on re-read state, then a fill."""
        c, decision = verdict.candidate, verdict.decision
        approvals = issue_approvals(
            decision,
            c,
            authorities=tuple(Authority),
            issued_at=before.as_of,
            ttl=self._policy.approval_ttl,
        )
        self._audit.record(AuditKind.APPROVALS_ISSUED, decision.decision_id, approvals)
        desk = self._reload()
        fix = before.history.fixes[before.index]
        before.system = desk.state
        before.active_sha = desk.policy_sha256
        before.account_ = desk.account(fix, self._costs, reconciled=True)
        final = recheck_before_execution(
            original=decision, candidate=c, approvals=approvals, fresh=_inputs(before)
        )
        if not final.approved or final.risk_amount is None:
            return AgentReport(
                "execution",
                AgentStatus.BLOCK,
                f"re-check refused: {', '.join(final.blocking_rules)}",
            )
        units, risk = final.units, final.risk_amount.amount
        if len(desk.closed) < SMALL_SAMPLE:  # docs/04 section 6: half risk until 30 trades
            halved = (units / 2).to_integral_value(rounding=ROUND_FLOOR)
            units, risk = halved, risk * halved / final.units
        if units <= 0:
            return AgentReport("execution", AgentStatus.BLOCK, "size rounds down to nothing")
        self._audit.record(
            AuditKind.PAPER_ENTRY,
            c.candidate_id,
            {
                "position_id": c.candidate_id,
                "symbol": c.symbol,
                "side": c.side,
                "units": units,
                "entry": c.entry,
                "stop_loss": c.stop_loss,
                "take_profit": c.take_profit,
                "risk_usd": risk,
                "day": before.day,
                "detector": c.detector,
            },
        )
        return AgentReport(
            "execution", AgentStatus.OK, f"paper {c.side} {units:f} {c.symbol} at {c.entry:f}"
        )

    def _guard(self, s: Situation, desk: Desk) -> None:
        """Automatic tightening: shocks, drawdown and losing streaks halt the desk."""
        shocks = [m.symbol for m in s.markets_.values() if m.circuit_breaker_active]
        account = s.account_
        peak = account.peak_equity.amount
        drawdown = (peak - account.equity.amount) / peak * 100
        reason = ""
        if shocks:
            reason = f"price shock in {', '.join(shocks)}"
        elif drawdown >= self._policy.max_drawdown.value:
            reason = f"drawdown {drawdown:.1f}%"
        elif desk.streak >= STREAK_HALT:
            reason = f"{desk.streak} consecutive losses"
        if reason and desk.state.trading_state is not TradingState.HALTED:
            machine = AuditedStateMachine(desk.state, self._audit)
            machine.request(
                TradingState.HALTED,
                actor=Actor(ActorKind.AUTO, "desk"),
                reason=reason,
                at=max(self._clock(), desk.state.since),
            )

    def _close(
        self,
        history: RateHistory,
        index: int,
        verdicts: Sequence[Verdict],
        reports: Sequence[AgentReport],
        *,
        decided: bool,
    ) -> None:
        fix, desk = history.fixes[index], self._reload()
        if reports:
            self._audit.record(
                AuditKind.AGENT_REPORT, fix.day.isoformat(), {"day": fix.day, "reports": reports}
            )
        self._audit.record(
            AuditKind.DESK_CYCLE,
            fix.day.isoformat(),
            {
                "day": fix.day,
                "equity": desk.equity(fix, self._costs).quantize(Decimal("0.01")),
                "decided": decided,
                "prices": {s: fix.mid(s) for s in PAIRS},
                "verdicts": [
                    {
                        "candidate": v.candidate.candidate_id,
                        "approved": v.approved,
                        "confidence": v.confidence,
                        "explanation": v.explanation,
                    }
                    for v in verdicts
                ],
            },
        )


# ----------------------------------------------------------------------------- the desk


class DeskService:
    def __init__(
        self,
        directory: Path,
        *,
        clock: Clock = utc_now,
        perception: Perception | None = None,
        policy_path: Path = POLICY_PATH,
    ) -> None:
        self.directory = directory
        self._clock, self._perception, self._policy_path = clock, perception, policy_path
        self._archive = RateArchive(directory / "rates")
        self._chain = directory / "audit.jsonl"
        self._anchor = directory / "head.json"
        self._halt_flag = directory / "HALT"
        self._shadow_path = directory / "shadow.jsonl"
        self._research_path = directory / "research.json"

    # ---- chain

    def _open(self) -> JsonlAuditSink:
        try:
            sink = JsonlAuditSink(self._chain)
        except (AuditChainError, ValueError, KeyError) as exc:
            raise DeskError(f"the audit chain is broken: {exc}") from exc
        if self._anchor.exists():
            head = json.loads(self._anchor.read_text(encoding="utf-8"))
            at = next((r for r in sink if r.seq == head["seq"]), None)
            if at is None or at.hash != head["hash"]:
                raise DeskError("the audit chain does not contain its recorded head")
        return sink

    def _desk(self) -> Desk:
        desk = fold(self._open())
        if desk is None:
            raise DeskError("the desk is not open yet: run `sentinel desk open`")
        if self._halt_flag.exists() and desk.state.trading_state is not TradingState.HALTED:
            actor = Actor(ActorKind.HUMAN, "halt-flag")
            since, reason = desk.state.since, "halt requested; being recorded"
            desk.state = SystemState(desk.state.mode, TradingState.HALTED, since, reason, actor)
        return desk

    @contextlib.contextmanager
    def _operation(self) -> Iterator[None]:
        with _locked(self.directory / "desk.lock"):
            self._record_waiting_halt()
            try:
                yield
            finally:
                self._record_waiting_halt()
                tail = self._open().tail()
                if tail is not None:
                    head = json.dumps({"seq": tail.seq, "hash": tail.hash})
                    atomic_write(self._anchor, head.encode("ascii"))

    def _log(self) -> AuditLog:
        return AuditLog(self._open(), clock=self._clock)

    def _world(self) -> Perception:
        if self._perception is None:
            raise DeskError("no access to data sources")
        return self._perception

    # ---- operations

    def open(self) -> None:
        with self._operation():
            if fold(self._open()) is not None:
                raise DeskError("the desk is already open")
            policy = load_policy(self._policy_path)
            self._log().record(
                AuditKind.DESK_OPENED,
                "desk",
                {
                    "mode": SystemMode.SHADOW,
                    "policy_id": policy.policy_id,
                    "policy_sha256": policy.sha256,
                    "start_balance": START_BALANCE,
                },
            )

    def refresh(self, *, accept_revision: bool = False) -> RateHistory:
        with self._operation():
            return self._archive.save(
                self._world().rates(), fetched_at=self._clock(), accept_revision=accept_revision
            )

    def research(self) -> dict[str, Any]:
        with self._operation():
            self._desk()
            result = run_research(self._archive.load())
            atomic_write(self._research_path, json.dumps(result, indent=1).encode("utf-8"))
            self._log().record(
                AuditKind.RESEARCH_RECORDED,
                result["history_sha256"],
                {
                    "approved_detectors": result["approved_detectors"],
                    "grade": result["grade"],
                    "detectors": [f["chosen"] for f in result["families"].values()],
                    "history_sha256": result["history_sha256"],
                    "last_day": result["last_day"],
                },
            )
            return result

    def _evidence(self) -> dict[str, Any]:
        try:
            data: dict[str, Any] = json.loads(self._research_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}  # no evidence: the portfolio agent then assumes the worst
        return data

    def cycle(self) -> list[Verdict]:
        """Process every fix since the last cycle. Only the newest may open a trade."""
        with self._operation():
            desk, history, now = self._desk(), self._archive.load(), self._clock()
            if fix_time(history.last.day) > now:
                raise DeskError("the newest fix is dated in the future")
            last = len(history) - 1
            if last < WARMUP:
                raise DeskError("not enough price history")
            first = last
            if desk.last_day is not None:
                first = next((i for i, d in enumerate(history.days) if d > desk.last_day), last + 1)
            detectors = [by_id(d) for d in desk.research.get("detectors", [])]
            verdicts: list[Verdict] = []
            for i in range(first, last + 1):
                as_of = fix_time(history.days[i])
                decide = i == last and now - as_of <= ENTRY_WINDOW
                calendar, news = self._perceive(as_of) if decide else (None, None)
                runner = Cycle(
                    sink=self._open(),
                    shadow=JsonlShadowStore(self._shadow_path),
                    clock=self._clock,
                    policy=load_policy(self._policy_path),
                    reload=self._desk,
                )
                verdicts += runner.run(
                    history,
                    i,
                    calendar=calendar,
                    news=news,
                    detectors=detectors,
                    evidence=self._evidence(),
                    decide=decide,
                )
            return verdicts

    def _perceive(self, as_of: datetime) -> tuple[CalendarSnapshot | None, NewsRiskSnapshot | None]:
        """Failures become missing inputs, which the risk kernel blocks on."""
        calendar: CalendarSnapshot | None = None
        news: NewsRiskSnapshot | None = None
        with contextlib.suppress(Exception):
            calendar = self._world().calendar(as_of)
        with contextlib.suppress(Exception):
            news = self._world().news(as_of)
        return calendar, news

    def halt(self, *, identity: str, reason: str) -> bool:
        """The kill switch. The flag stops entries at once, even if a cycle holds the lock;
        True once the halt is also on the record."""
        flag = json.dumps({"identity": identity, "reason": reason})
        atomic_write(self._halt_flag, flag.encode("utf-8"))
        with contextlib.suppress(DeskError), self._operation():
            pass  # every operation records a waiting halt
        return not self._halt_flag.exists()

    def _record_waiting_halt(self) -> None:
        if not self._halt_flag.exists():
            return
        desk = fold(self._open())
        if desk is None:
            return
        identity, reason = "halt-flag", "a HALT file was found"
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            order = json.loads(self._halt_flag.read_text(encoding="utf-8"))
            identity, reason = str(order["identity"]), str(order["reason"])
        if desk.state.trading_state is not TradingState.HALTED:
            AuditedStateMachine(desk.state, self._log()).request(
                TradingState.HALTED,
                actor=Actor(ActorKind.HUMAN, identity.strip() or "halt-flag"),
                reason=reason.strip() or "no reason given",
                at=max(self._clock(), desk.state.since),
            )
        self._halt_flag.unlink(missing_ok=True)

    def recover(self) -> str:
        """Set aside a last line cut short by a crash. Anything else broken is left alone."""
        with _locked(self.directory / "desk.lock"):
            raw = self._chain.read_bytes()
            body, _, torn = raw.rpartition(b"\n")
            if not torn:
                self._open()
                return "the audit chain is complete; nothing to recover"
            stamp = self._clock().strftime("%Y%m%dT%H%M%SZ")
            atomic_write(self._chain.with_name(f"audit.torn-{stamp}"), torn)
            atomic_write(self._chain, body + b"\n" if body else b"")
            self._open()
            return f"set aside an incomplete last record ({len(torn)} bytes)"

    def change_state(self, target: TradingState, *, identity: str, reason: str) -> None:
        if target is TradingState.HALTED:
            raise DeskError("use halt")
        with self._operation():
            desk = self._desk()
            AuditedStateMachine(desk.state, self._log()).request(
                target, actor=Actor(ActorKind.HUMAN, identity), reason=reason, at=self._clock()
            )

    def lessons(self) -> dict[str, Any]:
        records: list[ShadowTradeRecord] = list(JsonlShadowStore(self._shadow_path))
        return lesson_report(records, self._archive.load())

    def backup(self, target: Path) -> Path:
        """Copy the whole desk, consistently, under the lock."""
        import shutil  # noqa: PLC0415

        with self._operation():
            stamp = self._clock().strftime("%Y%m%dT%H%M%SZ")
            out = target / f"sentinel-desk-{stamp}"
            shutil.copytree(
                self.directory, out, ignore=shutil.ignore_patterns("desk.lock", "*.tmp")
            )
            return out

    # ---- reading

    def status(self) -> dict[str, Any]:
        desk, now = self._desk(), self._clock()
        problems = []
        last_fix: date | None = None
        try:
            last_fix = self._archive.load().last.day
        except DomainError as exc:
            problems.append(str(exc))
        if last_fix is not None and (now.date() - last_fix).days > 4:
            problems.append(f"prices are old: last fix {last_fix}")
        if last_fix is not None and desk.last_day != last_fix:
            problems.append("a newer fix is waiting: run a cycle")
        if not desk.research:
            problems.append("research has not been run")
        if load_policy(self._policy_path).sha256 != desk.policy_sha256:
            problems.append("the policy file differs from the one the desk was opened with")
        problems += [
            f"{r['agent']} failed: {r['summary']}" for r in desk.reports if r["status"] == "FAILED"
        ]
        return {
            "checked_at": now.isoformat(),
            "healthy": not problems,
            "problems": problems,
            "trading_state": desk.state.trading_state.value,
            "state_reason": desk.state.reason,
            "state_since": desk.state.since.isoformat(),
            "last_fix": None if last_fix is None else last_fix.isoformat(),
            "last_cycle": None if desk.last_day is None else desk.last_day.isoformat(),
            "start_balance": str(desk.start_balance),
            "balance": str(desk.balance),
            "equity": str(desk.marks[-1][1] if desk.marks else desk.start_balance),
            "positions": [
                {
                    "symbol": p.symbol,
                    "side": p.side.value,
                    "units": str(p.units),
                    "entry": str(p.entry),
                    "stop": str(p.stop_loss),
                    "target": str(p.take_profit),
                    "since": p.day.isoformat(),
                }
                for p in desk.positions.values()
            ],
            "closed_trades": len(desk.closed),
            "recent_trades": desk.closed[-10:],
            "approved_detectors": sorted(desk.approved_detectors),
            "watched_detectors": desk.research.get("detectors", []),
            "agents": desk.reports,
            "prices": desk.last_cycle.get("prices", {}),
            "verdicts": desk.last_cycle.get("verdicts", []),
            "live_trading": "impossible: no broker connection, execution disabled in code",
        }


# ----------------------------------------------------------------------------- replay


class _NullShadow:
    def record(self, record: ShadowTradeRecord) -> None:
        pass


def replay(history: RateHistory, *, start: date, policy: RiskPolicy, drill: bool = False) -> Desk:
    """Run the real cycle over past fixes: agents, kernel, approvals, ledger, all of it.

    History has no record of past news or event calendars, so both are assumed quiet and
    say so in their source names. ``drill`` lifts the critic's and the ruin vetoes, to exercise
    the machinery behind them; its results are never evidence.
    """
    sink = InMemoryAuditSink()
    moment = [fix_time(start)]
    audit = AuditLog(sink, clock=lambda: moment[0])
    audit.record(
        AuditKind.DESK_OPENED,
        "replay",
        {
            "mode": SystemMode.BACKTEST,
            "policy_sha256": policy.sha256,
            "start_balance": START_BALANCE,
        },
    )

    def reload() -> Desk:
        desk = fold(sink)
        if desk is None:
            raise DeskError("replay chain is empty")
        return desk

    for target in (TradingState.NO_NEW_TRADES, TradingState.ACTIVE):
        AuditedStateMachine(reload().state, audit).request(
            target, actor=Actor(ActorKind.HUMAN, "replay"), reason="replay", at=moment[0]
        )
    detectors = [DETECTORS[1], DETECTORS[6]]
    evidence: dict[str, Any] = {}
    if drill:
        evidence = {"families": {"assumed": {"oos_rs": [0.5] * 20}}}
    for i, day in enumerate(history.days):
        if day < start or i < WARMUP:
            continue
        at = moment[0] = fix_time(day)
        Cycle(
            sink=sink, shadow=_NullShadow(), clock=lambda: moment[0], policy=policy, reload=reload
        ).run(
            history,
            i,
            calendar=CalendarSnapshot(
                SnapshotId(f"replay:{day}"),
                at,
                (),
                ("assumed-quiet-a", "assumed-quiet-b"),
                source_agreement=True,
            ),
            news=NewsRiskSnapshot(
                SnapshotId(f"replay:{day}"),
                at,
                tuple(
                    CurrencyNewsRisk(c, Decimal(0), tripwire_active=False)
                    for c in (Currency.USD, Currency.EUR, Currency.GBP, Currency.JPY)
                ),
            ),
            detectors=detectors,
            evidence=evidence,
            decide=True,
            drill=drill,
        )
    return reload()
