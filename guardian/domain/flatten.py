"""Planning a flatten and governing how often one may happen."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from guardian.domain.exposure import VenueRead


@dataclass(frozen=True, slots=True)
class FlattenOrder:
    venue: str
    symbol: str
    side: str  # "buy" | "sell"
    qty: Decimal  # positive
    notional_usd: Decimal | None
    reason: str


@dataclass(frozen=True, slots=True)
class FlattenDecision:
    order: FlattenOrder | None
    reason: str


def plan_flatten(
    *,
    symbol: str,
    net: Decimal,
    reads: Sequence[VenueRead],
    max_notional_usd: Decimal,
) -> FlattenDecision:
    """Reduce ``net`` on the venue holding the largest same-sign position."""
    if net == 0:
        return FlattenDecision(None, "nothing to flatten")
    sign = 1 if net > 0 else -1
    candidates = [
        leg
        for read in reads
        if read.ok
        for leg in read.legs
        if leg.symbol == symbol and (leg.qty > 0) == (sign > 0) and leg.qty != 0
    ]
    if not candidates:
        return FlattenDecision(None, f"no venue holds the {'long' if sign > 0 else 'short'} side of {symbol}")
    biggest = max(candidates, key=lambda leg: abs(leg.qty))
    qty = min(abs(net), abs(biggest.qty))
    notional = None if biggest.price is None else qty * biggest.price
    if notional is not None and notional > max_notional_usd:
        return FlattenDecision(
            None,
            f"refused: {qty:f} {symbol} on {biggest.venue} is ${notional:.2f}, cap is ${max_notional_usd:.2f}",
        )
    order = FlattenOrder(
        venue=biggest.venue,
        symbol=symbol,
        side="sell" if sign > 0 else "buy",
        qty=qty,
        notional_usd=notional,
        reason=f"net {net:+f} {symbol}; {biggest.venue} holds {biggest.qty:+f}",
    )
    return FlattenDecision(order, "planned")


@dataclass(slots=True)
class FlattenGovernor:
    """Rate limits on flatten actions; state lives for the process lifetime."""

    cooldown: timedelta = timedelta(minutes=5)
    max_per_symbol_per_hour: int = 2
    _last_action: dict[tuple[str, str], datetime] = field(default_factory=dict)
    _actions: list[tuple[str, datetime]] = field(default_factory=list)

    def refusal(self, order: FlattenOrder, now: datetime) -> str | None:
        """Why this order may not go out now; None when it may."""
        last = self._last_action.get((order.venue, order.symbol))
        if last is not None and now - last < self.cooldown:
            return (
                f"cooldown: last flatten on {order.venue} {order.symbol} was {int((now - last).total_seconds())}s ago"
            )
        hour_ago = now - timedelta(hours=1)
        recent = sum(1 for symbol, at in self._actions if symbol == order.symbol and at > hour_ago)
        if recent >= self.max_per_symbol_per_hour:
            return f"cap: {recent} flatten actions on {order.symbol} in the last hour"
        return None

    def record(self, order: FlattenOrder, now: datetime) -> None:
        self._last_action[(order.venue, order.symbol)] = now
        self._actions.append((order.symbol, now))
