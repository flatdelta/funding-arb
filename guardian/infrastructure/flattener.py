"""Reduce-only market orders through the bot's gateways."""

from __future__ import annotations

from collections.abc import Mapping

from guardian.application.ports import FlattenResult
from guardian.domain.flatten import FlattenOrder
from guardian.infrastructure.bot_adapters import (
    Exchange,
    ExchangeGateway,
    OrderRequest,
    OrderStatus,
    OrderType,
    Quantity,
    Side,
    Symbol,
)


_STATUS = {
    OrderStatus.FILLED: "filled",
    OrderStatus.PARTIALLY_FILLED: "partially_filled",
    OrderStatus.REJECTED: "rejected",
}


class GatewayFlattener:
    def __init__(self, gateways: Mapping[str, ExchangeGateway], *, client_order_prefix: str = "grd") -> None:
        self._gateways = dict(gateways)
        self._prefix = client_order_prefix

    async def flatten(self, order: FlattenOrder) -> FlattenResult:
        gateway = self._gateways.get(order.venue)
        if gateway is None:
            return FlattenResult(status="failed", filled_qty=Quantity.zero().value, error="no gateway configured")
        request = OrderRequest(
            symbol=Symbol(order.symbol),
            exchange=Exchange(order.venue),
            side=Side.LONG if order.side == "buy" else Side.SHORT,
            quantity=Quantity(order.qty),
            order_type=OrderType.MARKET,
            reduce_only=True,
        )
        result = await gateway.place_order(request)
        status = _STATUS.get(result.status, "failed")
        error = None if status in ("filled", "partially_filled") else f"{result.status.value}"
        if result.reject_reason is not None:
            error = f"{error}: {result.reject_reason.value}"
        return FlattenResult(status=status, filled_qty=result.filled_quantity.value, error=error)
