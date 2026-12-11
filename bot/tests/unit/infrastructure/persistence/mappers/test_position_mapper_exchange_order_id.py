"""Regression tests for bug #4: exchange_order_id persistence."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import PositionId
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)
from bot.infrastructure.persistence.mappers.position_mapper import (
    model_to_position,
    position_to_model,
)
from bot.infrastructure.persistence.models.position_model import PositionModel


# LegFill


class TestLegFillExchangeOrderId:
    def test_default_exchange_order_id_is_none(self) -> None:
        """New-style construction without id keeps backward compat."""
        leg = LegFill(
            exchange="binance",
            side=Side.LONG,
            quantity=Quantity(Decimal("10")),
            price=Price(Decimal("100")),
        )
        assert leg.exchange_order_id is None

    def test_accepts_exchange_order_id(self) -> None:
        leg = LegFill(
            exchange="binance",
            side=Side.LONG,
            quantity=Quantity(Decimal("10")),
            price=Price(Decimal("100")),
            exchange_order_id="679987351",
        )
        assert leg.exchange_order_id == "679987351"


# Mapper roundtrip


def _make_open_position(
    *,
    long_exchange_order_id: str | None,
    short_exchange_order_id: str | None,
    long_leverage: Decimal | None = None,
    short_leverage: Decimal | None = None,
) -> Position:
    """Construct an OPEN Position with both legs carrying given ids."""
    pair = ExchangePair(
        long_exchange=Exchange("binance"),
        short_exchange=Exchange("aster"),
        dex_side=ExchangeKind("dex"),
    )
    position = Position(id=PositionId.generate(), symbol=Symbol("PLAYUSDT"), pair=pair)
    long_fill = LegFill(
        exchange="binance",
        side=Side.LONG,
        quantity=Quantity(Decimal("146")),
        price=Price(Decimal("0.1363747")),
        exchange_order_id=long_exchange_order_id,
        leverage=long_leverage,
    )
    short_fill = LegFill(
        exchange="aster",
        side=Side.SHORT,
        quantity=Quantity(Decimal("-146")),
        price=Price(Decimal("0.1361700")),
        exchange_order_id=short_exchange_order_id,
        leverage=short_leverage,
    )
    position.open(
        long_fill=long_fill,
        short_fill=short_fill,
        entry_slippage=SlippagePct(Decimal("0.0001")),
        occurred_at=datetime.now(tz=UTC),
    )
    return position


class TestPositionMapperExchangeOrderIds:
    def test_roundtrip_preserves_both_ids(self) -> None:
        """Values set on LegFill survive to_model -> to_position unchanged."""
        position = _make_open_position(
            long_exchange_order_id="679987351",
            short_exchange_order_id="45485945",
        )
        now = datetime.now(tz=UTC)

        model = position_to_model(position, now=now)
        assert model.long_leg_exchange_order_id == "679987351"
        assert model.short_leg_exchange_order_id == "45485945"

        restored = model_to_position(model)
        assert restored.long_leg is not None
        assert restored.short_leg is not None
        assert restored.long_leg.exchange_order_id == "679987351"
        assert restored.short_leg.exchange_order_id == "45485945"

    def test_roundtrip_with_none_ids_yields_none(self) -> None:
        """None in LegFill -> None in model -> None in restored LegFill."""
        position = _make_open_position(
            long_exchange_order_id=None,
            short_exchange_order_id=None,
        )
        now = datetime.now(tz=UTC)

        model = position_to_model(position, now=now)
        assert model.long_leg_exchange_order_id is None
        assert model.short_leg_exchange_order_id is None

        restored = model_to_position(model)
        assert restored.long_leg is not None
        assert restored.short_leg is not None
        assert restored.long_leg.exchange_order_id is None
        assert restored.short_leg.exchange_order_id is None

    def test_legacy_model_row_loads_with_none_on_fills(self) -> None:
        """Simulates reading a row written before migration 0003 - both new columns are NULL."""
        now = datetime.now(tz=UTC)
        model = PositionModel(
            id="legacy-1",
            symbol="BTCUSDT",
            long_exchange="binance",
            short_exchange="aster",
            dex_side_kind="dex",
            state="open",
            opened_at=now,
            closed_at=None,
            long_leg_exchange="binance",
            long_leg_quantity=Decimal("1"),
            long_leg_price=Decimal("50000"),
            long_leg_exchange_order_id=None,  # legacy NULL
            short_leg_exchange="aster",
            short_leg_quantity=Decimal("-1"),
            short_leg_price=Decimal("50010"),
            short_leg_exchange_order_id=None,  # legacy NULL
            long_exit_price=None,
            short_exit_price=None,
            close_reason=None,
            entry_slippage_fraction=None,
            funding_received_usd=Decimal(0),
            fees_paid_usd=Decimal(0),
            last_basis_divergence_fraction=None,
            created_at=now,
            updated_at=now,
        )

        restored = model_to_position(model)

        assert restored.long_leg is not None
        assert restored.short_leg is not None
        assert restored.long_leg.exchange_order_id is None
        assert restored.short_leg.exchange_order_id is None
        assert restored.is_open  # state still reconstructed correctly


class TestPositionMapperLegLeverage:
    """Per-leg leverage (migration 0011, pre_liq defect-1) survives the roundtrip; legacy NULL rows
    load as None (-> config-leverage fallback).
    """

    def test_roundtrip_preserves_leg_leverage(self) -> None:
        position = _make_open_position(
            long_exchange_order_id="1",
            short_exchange_order_id="2",
            long_leverage=Decimal("4"),
            short_leverage=Decimal("2"),
        )
        model = position_to_model(position, now=datetime.now(tz=UTC))
        assert model.long_leg_leverage == Decimal("4")
        assert model.short_leg_leverage == Decimal("2")

        restored = model_to_position(model)
        assert restored.long_leg is not None
        assert restored.short_leg is not None
        assert restored.long_leg.leverage == Decimal("4")
        assert restored.short_leg.leverage == Decimal("2")

    def test_legacy_null_leverage_loads_as_none(self) -> None:
        now = datetime.now(tz=UTC)
        model = PositionModel(
            id="legacy-lev",
            symbol="BTCUSDT",
            long_exchange="binance",
            short_exchange="aster",
            dex_side_kind="dex",
            state="open",
            opened_at=now,
            closed_at=None,
            long_leg_exchange="binance",
            long_leg_quantity=Decimal("1"),
            long_leg_price=Decimal("50000"),
            long_leg_exchange_order_id=None,
            short_leg_exchange="aster",
            short_leg_quantity=Decimal("-1"),
            short_leg_price=Decimal("50010"),
            short_leg_exchange_order_id=None,
            long_exit_price=None,
            short_exit_price=None,
            close_reason=None,
            entry_slippage_fraction=None,
            funding_received_usd=Decimal(0),
            fees_paid_usd=Decimal(0),
            last_basis_divergence_fraction=None,
            created_at=now,
            updated_at=now,
        )
        restored = model_to_position(model)
        assert restored.long_leg is not None
        assert restored.long_leg.leverage is None
        assert restored.short_leg.leverage is None
