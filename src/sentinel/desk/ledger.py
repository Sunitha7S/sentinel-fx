"""The paper account, computed by folding the audit chain.

There is no second copy of the account that could disagree with the record: balance, open
positions, losing streak, trading state and research evidence are all read from the chain.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast

from sentinel.audit.chain import AuditKind, AuditRecord
from sentinel.backtest.trades import CostModel, net_move, quote
from sentinel.domain.instrument import DEFAULT_INSTRUMENTS
from sentinel.domain.rates import RateFix, fix_time
from sentinel.domain.snapshots import AccountSnapshot, OpenPosition
from sentinel.domain.system import Actor, ActorKind, SystemMode, SystemState, TradingState
from sentinel.domain.types import Currency, DomainError, Money, PositionId, Side, SnapshotId

__all__ = ["STREAK_HALT", "Desk", "Position", "fold", "pnl_usd"]

STREAK_HALT = 5


@dataclass(frozen=True, slots=True)
class Position:
    position_id: str
    symbol: str
    side: Side
    units: Decimal
    entry: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    risk_usd: Decimal
    day: date


def pnl_usd(p: Position, exit_price: Decimal, fix: RateFix, costs: CostModel) -> Decimal:
    move = net_move(
        symbol=p.symbol,
        side=p.side,
        entry=p.entry,
        exit_price=exit_price,
        calendar_days=(fix.day - p.day).days,
        costs=costs,
    )
    amount = move * p.units
    return amount / fix.mid("USD_JPY") if p.symbol == "USD_JPY" else amount


@dataclass
class Desk:
    """Everything the chain says about the desk."""

    opened_at: datetime
    state: SystemState
    policy_sha256: str
    start_balance: Decimal
    balance: Decimal
    positions: dict[str, Position] = field(default_factory=dict)
    closed: list[dict[str, Any]] = field(default_factory=list)
    marks: list[tuple[date, Decimal]] = field(default_factory=list)
    entry_days: list[date] = field(default_factory=list)
    version: int = 0
    streak: int = 0
    last_loss_at: datetime | None = None
    approved_detectors: frozenset[str] = frozenset()
    research: dict[str, Any] = field(default_factory=dict)
    last_cycle: dict[str, Any] = field(default_factory=dict)
    reports: list[dict[str, Any]] = field(default_factory=list)

    @property
    def last_day(self) -> date | None:
        return self.marks[-1][0] if self.marks else None

    @property
    def peak(self) -> Decimal:
        return max([self.start_balance, *(e for _, e in self.marks)])

    def unrealised(self, fix: RateFix, costs: CostModel) -> Decimal:
        total = Decimal(0)
        for p in self.positions.values():
            bid, ask = quote(fix.mid(p.symbol), p.symbol, costs)
            total += pnl_usd(p, bid if p.side is Side.LONG else ask, fix, costs)
        return total

    def equity(self, fix: RateFix, costs: CostModel) -> Decimal:
        return self.balance + self.unrealised(fix, costs)

    def _before(self, *, same: Any) -> Decimal:
        """Equity at the last mark that is *not* in the same period as the new one."""
        earlier = [e for d, e in self.marks if not same(d)]
        return earlier[-1] if earlier else self.start_balance

    def account(self, fix: RateFix, costs: CostModel, *, reconciled: bool) -> AccountSnapshot:
        usd, day, at = Currency.USD, fix.day, fix_time(fix.day)
        equity = self.equity(fix, costs)
        margin = Decimal(0)
        for p in self.positions.values():
            inst = DEFAULT_INSTRUMENTS[p.symbol]
            base_usd = Decimal(1) if inst.base is usd else fix.mid(p.symbol)
            margin += p.units * base_usd * inst.margin_rate
        return AccountSnapshot(
            snapshot_id=SnapshotId(f"paper:{day}:{self.version}"),
            as_of=at,
            state_version=self.version,
            currency=usd,
            balance=Money(self.balance, usd),
            equity=Money(equity, usd),
            peak_equity=Money(max(self.peak, equity), usd),
            day_start_equity=Money(self._before(same=lambda d: d == day), usd),
            week_start_equity=Money(
                self._before(same=lambda d: d.isocalendar()[:2] == day.isocalendar()[:2]), usd
            ),
            month_start_equity=Money(
                self._before(same=lambda d: (d.year, d.month) == (day.year, day.month)), usd
            ),
            margin_used=Money(margin, usd),
            open_positions=tuple(
                OpenPosition(
                    position_id=PositionId(p.position_id),
                    symbol=p.symbol,
                    side=p.side,
                    units=p.units,
                    entry_price=p.entry,
                    stop_loss=p.stop_loss,
                    risk_amount=Money(p.risk_usd, usd),
                )
                for p in self.positions.values()
            ),
            consecutive_losses=self.streak,
            last_loss_at=self.last_loss_at,
            trades_today=sum(1 for d in self.entry_days if d == day),
            reconciled_at=at,
            reconciliation_ok=reconciled,
        )


def _state(desk: Desk, p: dict[str, Any], at: datetime) -> None:
    source, target = TradingState(p["from_state"]), TradingState(p["to_state"])
    if source is not desk.state.trading_state:
        raise DomainError("state transition does not follow from the recorded state")
    actor = Actor(ActorKind(p["actor"]["kind"]), p["actor"]["identity"])
    desk.state = SystemState(desk.state.mode, target, at, p["reason"], actor)
    reviewed = source is TradingState.HALTED and target is TradingState.NO_NEW_TRADES
    if reviewed and actor.kind is ActorKind.HUMAN and desk.streak >= STREAK_HALT:
        desk.streak = 0  # the human review that the loss-streak halt demands


def _entry(desk: Desk, p: dict[str, Any]) -> None:
    position = Position(
        position_id=p["position_id"],
        symbol=p["symbol"],
        side=Side(p["side"]),
        units=Decimal(p["units"]),
        entry=Decimal(p["entry"]),
        stop_loss=Decimal(p["stop_loss"]),
        take_profit=Decimal(p["take_profit"]),
        risk_usd=Decimal(p["risk_usd"]),
        day=date.fromisoformat(p["day"]),
    )
    if position.position_id in desk.positions:
        raise DomainError(f"duplicate paper position {position.position_id}")
    desk.positions[position.position_id] = position
    desk.entry_days.append(position.day)
    desk.version += 1


def _exit(desk: Desk, p: dict[str, Any]) -> None:
    if desk.positions.pop(p["position_id"], None) is None:
        raise DomainError(f"exit of unknown paper position {p['position_id']}")
    pnl = Decimal(p["pnl_usd"])
    desk.balance += pnl
    desk.closed.append(p)
    desk.version += 1
    if pnl < 0:
        desk.streak += 1
        desk.last_loss_at = fix_time(date.fromisoformat(p["day"]))
    else:
        desk.streak = 0


def fold(records: Iterable[AuditRecord]) -> Desk | None:
    """Rebuild the desk from its chain. ``None`` if it was never opened."""
    desk: Desk | None = None
    for record in records:
        p = cast("dict[str, Any]", record.payload)
        if record.kind is AuditKind.DESK_OPENED:
            if desk is not None:
                raise DomainError("the desk was opened twice")
            opened = record.recorded_at
            desk = Desk(
                opened_at=opened,
                state=SystemState(
                    mode=SystemMode(p["mode"]),
                    trading_state=TradingState.HALTED,
                    since=opened,
                    reason="initial state: trading requires explicit human activation",
                    actor=Actor(ActorKind.AUTO, "bootstrap"),
                ),
                policy_sha256=p["policy_sha256"],
                start_balance=Decimal(p["start_balance"]),
                balance=Decimal(p["start_balance"]),
            )
            continue
        if desk is None:
            raise DomainError("the chain does not start with the desk being opened")
        if record.kind is AuditKind.STATE_TRANSITION:
            _state(desk, p, record.recorded_at)
        elif record.kind is AuditKind.PAPER_ENTRY:
            _entry(desk, p)
        elif record.kind is AuditKind.PAPER_EXIT:
            _exit(desk, p)
        elif record.kind is AuditKind.DESK_CYCLE:
            desk.marks.append((date.fromisoformat(p["day"]), Decimal(p["equity"])))
            desk.last_cycle = p
        elif record.kind is AuditKind.AGENT_REPORT:
            desk.reports = p["reports"]
        elif record.kind is AuditKind.RESEARCH_RECORDED:
            desk.approved_detectors = frozenset(p["approved_detectors"])
            desk.research = p
    return desk
