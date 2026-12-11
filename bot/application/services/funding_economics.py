from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal


# One TRC20 hop from the binance hub, what every CEX destination costs.
DEFAULT_LANE_COST_USD = Decimal("1.50")

DEFAULT_LANE_COSTS_USD: Mapping[str, Decimal] = {
    "aster": Decimal("0.30"),
    "hyperliquid": Decimal("0.30"),
    "lighter": Decimal("0.30"),
}


def lane_cost_usd(venue: str, costs: Mapping[str, Decimal]) -> Decimal:
    """What one top-up of `venue` costs; unknown venues pay a hub hop."""
    return costs.get(venue, DEFAULT_LANE_COST_USD)


def top_up_is_uneconomic(
    *,
    ev_net_usd: Decimal,
    venues: Iterable[str],
    costs: Mapping[str, Decimal],
) -> tuple[bool, Decimal]:
    """(True, cost) when topping up every starved leg venue costs at least the candidate's expected
    net. A candidate with no positive expected net never justifies a transfer.
    """
    total = sum((lane_cost_usd(v, costs) for v in venues), Decimal(0))
    return total >= ev_net_usd, total
