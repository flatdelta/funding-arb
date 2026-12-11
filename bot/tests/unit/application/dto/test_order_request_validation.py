from __future__ import annotations

from decimal import Decimal

import pytest

from bot.application.dto.order import (
    OrderRejectReason,
    OrderRequest,
    OrderResult,
    OrderStatus,
    OrderTimeInForce,
    OrderType,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


class TestOrderRequestValidation:
    def _kw(self, **overrides: object) -> dict[str, object]:
        base = {
            "symbol": Symbol("BTCUSDT"),
            "exchange": Exchange("binance"),
            "side": Side.LONG,
            "quantity": Quantity(Decimal("0.1")),
            "order_type": OrderType.MARKET,
        }
        base.update(overrides)
        return base

    def test_market_order_constructs_with_safe_defaults(self) -> None:
        req = OrderRequest(**self._kw())  # type: ignore[arg-type]
        assert req.order_type is OrderType.MARKET
        assert req.post_only is False
        assert req.time_in_force is OrderTimeInForce.GTC
        assert req.limit_price is None

    def test_limit_order_requires_limit_price(self) -> None:
        with pytest.raises(ValueError, match="LIMIT orders require limit_price"):
            OrderRequest(**self._kw(order_type=OrderType.LIMIT))  # type: ignore[arg-type]

    def test_limit_order_with_price_succeeds(self) -> None:
        req = OrderRequest(
            **self._kw(  # type: ignore[arg-type]
                order_type=OrderType.LIMIT,
                limit_price=Price(Decimal("50000")),
            )
        )
        assert req.order_type is OrderType.LIMIT
        assert req.limit_price is not None

    def test_post_only_market_order_rejected(self) -> None:
        with pytest.raises(ValueError, match="post_only=True is only valid for LIMIT"):
            OrderRequest(**self._kw(post_only=True))  # type: ignore[arg-type]

    def test_post_only_limit_order_succeeds(self) -> None:
        req = OrderRequest(
            **self._kw(  # type: ignore[arg-type]
                order_type=OrderType.LIMIT,
                limit_price=Price(Decimal("50000")),
                post_only=True,
            )
        )
        assert req.post_only is True
        assert req.order_type is OrderType.LIMIT

    def test_time_in_force_defaults_gtc(self) -> None:
        req = OrderRequest(**self._kw())  # type: ignore[arg-type]
        assert req.time_in_force is OrderTimeInForce.GTC

    def test_time_in_force_ioc_set_via_constructor(self) -> None:
        req = OrderRequest(
            **self._kw(  # type: ignore[arg-type]
                order_type=OrderType.LIMIT,
                limit_price=Price(Decimal("50000")),
                time_in_force=OrderTimeInForce.IOC,
            )
        )
        assert req.time_in_force is OrderTimeInForce.IOC


class TestOrderRejectReasonEnum:
    def test_would_cross_value(self) -> None:
        assert OrderRejectReason.WOULD_CROSS.value == "would_cross"

    def test_unknown_value(self) -> None:
        assert OrderRejectReason.UNKNOWN.value == "unknown"


class TestOrderTimeInForceEnum:
    def test_three_values_supported(self) -> None:
        assert {t.value for t in OrderTimeInForce} == {"GTC", "IOC", "FOK"}


class TestIsImmediate:
    """MARKET and IOC/FOK LIMIT orders cannot rest on the book."""

    def _req(self, **overrides: object) -> OrderRequest:
        kw: dict[str, object] = {
            "symbol": Symbol("BTCUSDT"),
            "exchange": Exchange("binance"),
            "side": Side.LONG,
            "quantity": Quantity(Decimal("0.1")),
            "order_type": OrderType.LIMIT,
            "limit_price": Price(Decimal("60000")),
        }
        kw.update(overrides)
        return OrderRequest(**kw)  # type: ignore[arg-type]

    def test_market_is_immediate(self) -> None:
        assert self._req(order_type=OrderType.MARKET, limit_price=None).is_immediate

    @pytest.mark.parametrize("tif", [OrderTimeInForce.IOC, OrderTimeInForce.FOK])
    def test_ioc_and_fok_limits_are_immediate(self, tif: OrderTimeInForce) -> None:
        assert self._req(time_in_force=tif).is_immediate

    def test_gtc_limit_rests(self) -> None:
        assert not self._req().is_immediate


class TestOrderResultVerdicts:
    def _res(self, status: OrderStatus) -> OrderResult:
        return OrderResult(
            request=None,  # type: ignore[arg-type]
            status=status,
            fill_price=None,
            filled_quantity=Quantity(Decimal(0)),
            fees_paid=Money.zero(),
            exchange_order_id=None,
            filled_at=None,
        )

    @pytest.mark.parametrize(
        ("status", "failed"),
        [
            (OrderStatus.REJECTED, True),
            (OrderStatus.FAILED, True),
            (OrderStatus.CANCELLED, False),
            (OrderStatus.FILLED, False),
        ],
    )
    def test_is_failed_means_the_venue_said_no(self, status: OrderStatus, failed: bool) -> None:
        assert self._res(status).is_failed is failed
