"""One trade, resolved against daily fixes with pessimistic costs.

The same code resolves backtest, shadow and paper trades. A stop is noticed at the first fix
at or beyond it and filled at that fix (so a loss can exceed 1R, and here often does); a
target fills at the target, never better. Touches between fixes are invisible in this data.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Final

from sentinel.domain.decision import SignalCandidate
from sentinel.domain.instrument import DEFAULT_INSTRUMENTS
from sentinel.domain.rates import RateHistory, fix_time
from sentinel.domain.types import CandidateId, Side
from sentinel.indicators.daily import atr_h1

__all__ = [
    "MAX_HOLD_FIXES",
    "WARMUP",
    "CostModel",
    "Exit",
    "TradeOutcome",
    "build_candidate",
    "check_exit",
    "net_move",
    "quote",
    "simulate",
]

MAX_HOLD_FIXES: Final = 10
WARMUP: Final = 300
STOP_ATR_H1: Final = Decimal("3.9")
TARGET_MULTIPLE: Final = Decimal("2.2")
_BASE_SPREAD_PIPS: Final = {
    "EUR_USD": Decimal("1.0"),
    "GBP_USD": Decimal("1.5"),
    "USD_JPY": Decimal("1.2"),
}


@dataclass(frozen=True, slots=True)
class CostModel:
    """Assumed, not observed: reference rates carry no spread. ``stress`` scales everything."""

    stress: Decimal = Decimal(1)
    spread_factor: Decimal = Decimal("1.25")
    slippage_pips: Decimal = Decimal("0.2")
    stop_slippage_pips: Decimal = Decimal("0.4")
    financing_pips_per_day: Decimal = Decimal("0.5")
    neutral_fills: bool = False
    """Diagnostic only: fill targets at the fix too, so that late stop fills are not the only
    overshoot. Never used to judge a strategy."""

    def spread(self, symbol: str) -> Decimal:
        return self.pips(symbol, _BASE_SPREAD_PIPS[symbol] * self.spread_factor)

    def pips(self, symbol: str, pips: Decimal) -> Decimal:
        return pips * self.stress * DEFAULT_INSTRUMENTS[symbol].pip_size


@dataclass(frozen=True, slots=True)
class Exit:
    price: Decimal
    reason: str


@dataclass(frozen=True, slots=True)
class TradeOutcome:
    symbol: str
    side: Side
    detector: str
    entry_day: date
    exit_day: date
    exit_reason: str
    r: Decimal


def quote(mid: Decimal, symbol: str, costs: CostModel) -> tuple[Decimal, Decimal]:
    half = costs.spread(symbol) / 2
    return mid - half, mid + half


def build_candidate(
    *,
    symbol: str,
    side: Side,
    detector: str,
    closes: Sequence[Decimal],
    mid: Decimal,
    day: date,
    costs: CostModel,
) -> SignalCandidate | None:
    """A candidate at the fix of ``day``, from ``closes`` that all precede it."""
    hourly = atr_h1(closes)
    if hourly is None:
        return None
    bid, ask = quote(mid, symbol, costs)
    entry = ask if side is Side.LONG else bid
    distance = STOP_ATR_H1 * hourly
    at = fix_time(day)
    return SignalCandidate(
        candidate_id=CandidateId(f"{day}:{symbol}:{detector}"),
        symbol=symbol,
        side=side,
        detector=detector,
        entry=entry,
        stop_loss=entry - side.sign * distance,
        take_profit=entry + side.sign * distance * TARGET_MULTIPLE,
        created_at=at,
        expires_at=at + timedelta(minutes=15),
        expected_hold=timedelta(days=MAX_HOLD_FIXES),
    )


def check_exit(
    *,
    symbol: str,
    side: Side,
    stop_loss: Decimal,
    take_profit: Decimal,
    mid: Decimal,
    fixes_held: int,
    costs: CostModel,
) -> Exit | None:
    bid, ask = quote(mid, symbol, costs)
    price = bid if side is Side.LONG else ask
    sign = side.sign
    if (price - stop_loss) * sign <= 0:
        return Exit(price - sign * costs.pips(symbol, costs.stop_slippage_pips), "STOP")
    if (price - take_profit) * sign >= 0:
        return Exit(price if costs.neutral_fills else take_profit, "TARGET")
    if fixes_held >= MAX_HOLD_FIXES:
        return Exit(price, "TIME")
    return None


def net_move(
    *,
    symbol: str,
    side: Side,
    entry: Decimal,
    exit_price: Decimal,
    calendar_days: int,
    costs: CostModel,
) -> Decimal:
    """Price move in the trade's favour after entry slippage and financing."""
    drag = costs.pips(symbol, costs.slippage_pips + costs.financing_pips_per_day * calendar_days)
    return (exit_price - entry) * side.sign - drag


def simulate(
    history: RateHistory, c: SignalCandidate, entry_index: int, costs: CostModel
) -> TradeOutcome | None:
    """Follow a candidate filled at ``entry_index``. ``None`` while it is still open."""
    mids, days = history.mids(c.symbol), history.days
    risk = abs(c.entry - c.stop_loss)
    for i in range(entry_index + 1, len(mids)):
        done = check_exit(
            symbol=c.symbol,
            side=c.side,
            stop_loss=c.stop_loss,
            take_profit=c.take_profit,
            mid=mids[i],
            fixes_held=i - entry_index,
            costs=costs,
        )
        if done is not None:
            move = net_move(
                symbol=c.symbol,
                side=c.side,
                entry=c.entry,
                exit_price=done.price,
                calendar_days=(days[i] - days[entry_index]).days,
                costs=costs,
            )
            return TradeOutcome(
                symbol=c.symbol,
                side=c.side,
                detector=c.detector,
                entry_day=days[entry_index],
                exit_day=days[i],
                exit_reason=done.reason,
                r=move / risk,
            )
    return None
