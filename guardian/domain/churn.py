from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from guardian.domain.exposure import Finding, FindingKind


# A filled open leg whose position ended in one of these states is a trade (or
# an attempt still in flight), not churn.
SETTLED_STATES: frozenset[str] = frozenset({"open", "closed", "pending"})


@dataclass(frozen=True, slots=True)
class OpenLegFill:
    """A FILLED ``open_long`` / ``open_short`` order joined to its position's state."""

    symbol: str
    position_id: str
    created_at: datetime
    position_state: str | None = None


def detect_churn(
    fills: Iterable[OpenLegFill],
    *,
    now: datetime,
    window: timedelta,
    threshold: int,
) -> list[Finding]:
    """One finding per symbol with ``threshold`` or more one-leg attempts in the window."""
    since = now - window
    attempts: dict[str, set[str]] = defaultdict(set)
    for fill in fills:
        if fill.created_at < since or fill.created_at > now:
            continue
        if fill.position_state in SETTLED_STATES:
            continue
        attempts[fill.symbol].add(fill.position_id)

    out: list[Finding] = []
    for symbol in sorted(attempts):
        count = len(attempts[symbol])
        if count >= threshold:
            minutes = int(window.total_seconds() // 60)
            out.append(
                Finding(
                    kind=FindingKind.CHURN,
                    symbol=symbol,
                    actual=Decimal(count),
                    detail=f"{count} one-leg fills on {symbol} in the last {minutes} min (rolled back or abandoned)",
                )
            )
    return out
