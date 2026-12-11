"""M7 OrderFill domain entity - invariants + identity generation."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.domain.entities.order_fill import OrderFill, OrderFillId
from bot.domain.entities.order_types import OrderId
from bot.domain.errors import InvalidSymbolError


T0 = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)


def _ok_fill(**overrides: object) -> OrderFill:
    base: dict[str, object] = {
        "id": OrderFillId.new(),
        "order_id": OrderId(str(uuid.uuid4())),
        "price": Decimal(100),
        "qty": Decimal(1),
        "fee_usd": Decimal("0.01"),
        "fee_currency": "USDT",
        "is_maker": True,
        "exchange_fill_id": "ex-fill-1",
        "filled_at": T0,
        "created_at": T0,
    }
    base.update(overrides)
    return OrderFill(**base)  # type: ignore[arg-type]


class TestOrderFillId:
    def test_new_returns_unique_uuid(self) -> None:
        a = OrderFillId.new()
        b = OrderFillId.new()
        assert a != b
        assert len(a.value) == 36  # UUID4 with dashes

    def test_empty_id_rejected(self) -> None:
        with pytest.raises(InvalidSymbolError):
            OrderFillId("")
        with pytest.raises(InvalidSymbolError):
            OrderFillId("   ")


class TestOrderFillInvariants:
    def test_valid_fill_constructs(self) -> None:
        f = _ok_fill()
        assert f.qty == Decimal(1)
        assert f.is_maker is True

    def test_negative_qty_rejected(self) -> None:
        with pytest.raises(ValueError, match="qty must be positive"):
            _ok_fill(qty=Decimal(-1))

    def test_zero_qty_rejected(self) -> None:
        with pytest.raises(ValueError, match="qty must be positive"):
            _ok_fill(qty=Decimal(0))

    def test_zero_price_rejected(self) -> None:
        with pytest.raises(ValueError, match="price must be positive"):
            _ok_fill(price=Decimal(0))

    def test_negative_fee_allowed_for_rebate(self) -> None:
        # Maker rebates are real (Aster, HL, Lighter) - must accept.
        f = _ok_fill(fee_usd=Decimal("-0.001"))
        assert f.fee_usd < 0

    def test_empty_exchange_fill_id_rejected(self) -> None:
        with pytest.raises(ValueError, match="exchange_fill_id"):
            _ok_fill(exchange_fill_id="")

    def test_naive_filled_at_rejected(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            _ok_fill(filled_at=datetime(2026, 5, 15, 12, 0))  # noqa: DTZ001 - intentionally naive

    def test_naive_created_at_rejected(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            _ok_fill(created_at=datetime(2026, 5, 15, 12, 0))  # noqa: DTZ001 - intentionally naive

    def test_taker_fill_classification(self) -> None:
        f = _ok_fill(is_maker=False)
        assert f.is_maker is False
