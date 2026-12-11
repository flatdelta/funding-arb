from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from bot.application.dto.order import OrderRejectReason
from bot.domain.value_objects.money import Money, Price, Quantity
from guardian.domain.flatten import FlattenOrder
from guardian.infrastructure.bot_adapters import OrderRequest, OrderResult, OrderStatus, OrderType, Side
from guardian.infrastructure.flattener import GatewayFlattener


class _Gateway:
    def __init__(self, status: OrderStatus, filled: str = "0", reject: OrderRejectReason | None = None) -> None:
        self._status, self._filled, self._reject = status, Decimal(filled), reject
        self.requests: list[OrderRequest] = []

    async def place_order(self, request: OrderRequest) -> OrderResult:
        self.requests.append(request)
        return OrderResult(
            request=request,
            status=self._status,
            fill_price=Price(Decimal("0.03")) if self._filled else None,
            filled_quantity=Quantity(self._filled),
            fees_paid=Money(Decimal(0)),
            exchange_order_id="x1",
            filled_at=datetime(2026, 9, 8, tzinfo=UTC) if self._filled else None,
            reject_reason=self._reject,
        )


def _order(side: str = "buy") -> FlattenOrder:
    return FlattenOrder(
        venue="aster", symbol="ESPORTSUSDT", side=side, qty=Decimal("27065"), notional_usd=None, reason="r"
    )


async def test_sends_a_reduce_only_market_order_on_the_named_venue() -> None:
    gw = _Gateway(OrderStatus.FILLED, "27065")
    result = await GatewayFlattener({"aster": gw}).flatten(_order("buy"))  # type: ignore[dict-item]
    assert (result.status, result.filled_qty, result.error) == ("filled", Decimal("27065"), None)
    (req,) = gw.requests
    assert req.reduce_only is True and req.order_type is OrderType.MARKET
    assert req.side is Side.LONG and req.quantity.value == Decimal("27065")
    assert req.symbol.value == "ESPORTSUSDT" and req.exchange.name == "aster"


async def test_sell_maps_to_short_and_partial_fill_is_reported() -> None:
    gw = _Gateway(OrderStatus.PARTIALLY_FILLED, "100")
    result = await GatewayFlattener({"aster": gw}).flatten(_order("sell"))  # type: ignore[dict-item]
    assert result.status == "partially_filled" and result.filled_qty == Decimal("100")
    assert gw.requests[0].side is Side.SHORT


async def test_rejection_and_failure_carry_the_reason() -> None:
    rejected = await GatewayFlattener(
        {"aster": _Gateway(OrderStatus.REJECTED, reject=OrderRejectReason.UNKNOWN)}
    ).flatten(_order())  # type: ignore[dict-item]
    assert rejected.status == "rejected" and rejected.error == "rejected: unknown"
    failed = await GatewayFlattener({"aster": _Gateway(OrderStatus.FAILED)}).flatten(_order())  # type: ignore[dict-item]
    assert failed.status == "failed" and failed.error == "failed"


async def test_unknown_venue_never_sends() -> None:
    result = await GatewayFlattener({}).flatten(_order())
    assert result.status == "failed" and result.error == "no gateway configured"
