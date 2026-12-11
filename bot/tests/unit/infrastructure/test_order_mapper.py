"""Isolated unit tests for order_mapper."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from bot.domain.entities.order import Order
from bot.domain.entities.order_types import LegRole, OrderState
from bot.domain.entities.position_types import PositionId
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.persistence.mappers.order_mapper import (
    model_to_order,
    order_to_model,
)
from bot.infrastructure.persistence.models.order_model import OrderModel


T0 = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


def _fresh_pending() -> Order:
    return Order.new_pending(
        leg_role=LegRole.OPEN_LONG,
        exchange=Exchange("binance"),
        symbol=Symbol("BTCUSDT"),
        side=Side.LONG,
        order_type="market",
        quantity=Quantity(Decimal("0.1")),
        limit_price=None,
        position_id=PositionId("pos-1"),
        created_at=T0,
    )


# order_to_model


class TestOrderToModel:
    def test_pending_order_serialises_all_request_fields(self) -> None:
        order = _fresh_pending()
        model = order_to_model(order)

        assert isinstance(model, OrderModel)
        assert model.id == order.id.value
        assert model.client_order_id == order.client_order_id
        assert model.position_id == "pos-1"
        assert model.leg_role == "open_long"
        assert model.exchange == "binance"
        assert model.symbol == "BTCUSDT"
        assert model.side == "long"
        assert model.order_type == "market"
        assert model.quantity == Decimal("0.1")
        assert model.limit_price is None
        assert model.state == "pending"
        assert model.exchange_order_id is None
        assert model.fill_price is None
        assert model.filled_quantity is None
        assert model.fees_paid_usd == Decimal("0")
        assert model.error_code is None
        assert model.error_message is None
        assert model.created_at == T0
        assert model.submitted_at is None
        assert model.filled_at is None
        assert model.updated_at == T0

    def test_limit_order_with_position_none(self) -> None:
        order = Order.new_pending(
            leg_role=LegRole.OPEN_SHORT,
            exchange=Exchange("okx"),
            symbol=Symbol("ETHUSDT"),
            side=Side.SHORT,
            order_type="limit",
            quantity=Quantity(Decimal("1.5")),
            limit_price=Price(Decimal("2500.12345")),
            position_id=None,
            created_at=T0,
        )
        model = order_to_model(order)

        assert model.position_id is None
        assert model.order_type == "limit"
        assert model.limit_price == Decimal("2500.12345")

    def test_filled_order_serialises_fill_fields(self) -> None:
        order = _fresh_pending()
        order.mark_filled(
            exchange_order_id="binance-12345",
            fill_price=Price(Decimal("60000.75")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.usd("3.5"),
            occurred_at=T0,
        )
        model = order_to_model(order)

        assert model.state == "filled"
        assert model.exchange_order_id == "binance-12345"
        assert model.fill_price == Decimal("60000.75")
        assert model.filled_quantity == Decimal("0.1")
        assert model.fees_paid_usd == Decimal("3.5")
        assert model.filled_at == T0
        assert model.submitted_at == T0  # back-filled by mark_filled
        assert model.updated_at == T0

    def test_unknown_order_serialises_error_trail(self) -> None:
        order = _fresh_pending()
        order.mark_unknown(
            error_code="ReadTimeout",
            error_message="exchange API timed out",
            occurred_at=T0,
        )
        model = order_to_model(order)

        assert model.state == "unknown"
        assert model.error_code == "ReadTimeout"
        assert model.error_message == "exchange API timed out"

    def test_preserves_full_decimal_precision(self) -> None:
        order = Order.new_pending(
            leg_role=LegRole.OPEN_LONG,
            exchange=Exchange("binance"),
            symbol=Symbol("BTCUSDT"),
            side=Side.LONG,
            order_type="limit",
            quantity=Quantity(Decimal("0.123456789012345678")),
            limit_price=Price(Decimal("60000.987654321098765432")),
            position_id=None,
            created_at=T0,
        )
        model = order_to_model(order)

        assert model.quantity == Decimal("0.123456789012345678")
        assert model.limit_price == Decimal("60000.987654321098765432")


# model_to_order


class TestModelToOrder:
    def test_reconstructs_all_fields(self) -> None:
        # Build a fully populated model by going through order_to_model (single
        # source of truth for field mapping) and then converting back; any
        # drift signals a mapping asymmetry.
        original = _fresh_pending()
        original.mark_filled(
            exchange_order_id="ex-999",
            fill_price=Price(Decimal("100.5")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.usd("0.50"),
            occurred_at=T0,
        )
        model = order_to_model(original)
        reconstructed = model_to_order(model)

        assert reconstructed.id == original.id
        assert reconstructed.client_order_id == original.client_order_id
        assert reconstructed.position_id == original.position_id
        assert reconstructed.leg_role is original.leg_role
        assert reconstructed.exchange == original.exchange
        assert reconstructed.symbol == original.symbol
        assert reconstructed.side is original.side
        assert reconstructed.order_type == original.order_type
        assert reconstructed.quantity == original.quantity
        assert reconstructed.limit_price == original.limit_price
        assert reconstructed.reference_price == original.reference_price
        assert reconstructed.state is original.state
        assert reconstructed.exchange_order_id == original.exchange_order_id
        assert reconstructed.fill_price == original.fill_price
        assert reconstructed.filled_quantity == original.filled_quantity
        assert reconstructed.fees_paid == original.fees_paid
        assert reconstructed.error_code == original.error_code
        assert reconstructed.error_message == original.error_message
        assert reconstructed.created_at == original.created_at
        assert reconstructed.submitted_at == original.submitted_at
        assert reconstructed.filled_at == original.filled_at
        assert reconstructed.updated_at == original.updated_at

    def test_null_position_id_roundtrip(self) -> None:
        order = Order.new_pending(
            leg_role=LegRole.OPEN_LONG,
            exchange=Exchange("binance"),
            symbol=Symbol("BTCUSDT"),
            side=Side.LONG,
            order_type="market",
            quantity=Quantity(Decimal("1")),
            limit_price=None,
            position_id=None,
            created_at=T0,
        )
        model = order_to_model(order)
        back = model_to_order(model)
        assert back.position_id is None

    def test_naive_datetime_coerced_to_utc(self) -> None:
        """PG drivers sometimes return naive datetimes; mapper must coerce."""
        order = _fresh_pending()
        model = order_to_model(order)
        # Simulate a naive datetime returned from the driver
        model.created_at = model.created_at.replace(tzinfo=None)
        model.updated_at = model.updated_at.replace(tzinfo=None)
        back = model_to_order(model)
        assert back.created_at.tzinfo == UTC
        assert back.updated_at.tzinfo == UTC

    def test_all_order_states_roundtrip(self) -> None:
        """Every OrderState value must roundtrip without loss."""
        # Walk through each state via a sequence of legal transitions.

        # PENDING
        o = _fresh_pending()
        assert model_to_order(order_to_model(o)).state is OrderState.PENDING

        # SUBMITTED
        o.mark_submitted(exchange_order_id="x", occurred_at=T0)
        assert model_to_order(order_to_model(o)).state is OrderState.SUBMITTED

        # FILLED
        o.mark_filled(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.1")),
            fees_paid=Money.zero(),
            occurred_at=T0,
        )
        assert model_to_order(order_to_model(o)).state is OrderState.FILLED

        # REJECTED
        r = _fresh_pending()
        r.mark_rejected(error_code="E", error_message=None, occurred_at=T0)
        assert model_to_order(order_to_model(r)).state is OrderState.REJECTED

        # UNKNOWN
        u = _fresh_pending()
        u.mark_unknown(error_code="t", error_message=None, occurred_at=T0)
        assert model_to_order(order_to_model(u)).state is OrderState.UNKNOWN

        # FAILED (requires UNKNOWN first)
        u.mark_failed(error_code="gave_up", error_message=None, occurred_at=T0)
        assert model_to_order(order_to_model(u)).state is OrderState.FAILED

        # CANCELLED (from SUBMITTED)
        c = _fresh_pending()
        c.mark_submitted(exchange_order_id="x", occurred_at=T0)
        c.mark_cancelled(occurred_at=T0)
        assert model_to_order(order_to_model(c)).state is OrderState.CANCELLED

        # PARTIAL (from SUBMITTED)
        p = _fresh_pending()
        p.mark_submitted(exchange_order_id="x", occurred_at=T0)
        p.mark_partial(
            exchange_order_id="x",
            fill_price=Price(Decimal("1")),
            filled_quantity=Quantity(Decimal("0.05")),
            fees_paid=Money.usd("0.01"),
            occurred_at=T0,
        )
        assert model_to_order(order_to_model(p)).state is OrderState.PARTIAL

    def test_all_leg_roles_roundtrip(self) -> None:
        """Every LegRole value must serialise and deserialise."""
        for role in LegRole:
            o = Order.new_pending(
                leg_role=role,
                exchange=Exchange("binance"),
                symbol=Symbol("BTCUSDT"),
                side=Side.LONG,
                order_type="market",
                quantity=Quantity(Decimal("1")),
                limit_price=None,
                position_id=None,
                created_at=T0,
            )
            back = model_to_order(order_to_model(o))
            assert back.leg_role is role


class TestReferencePrice:
    """The mid a close order was decided against must survive persistence."""

    def test_defaults_to_none_when_not_supplied(self) -> None:
        assert _fresh_pending().reference_price is None

    def test_survives_the_round_trip(self) -> None:
        order = Order.new_pending(
            leg_role=LegRole.CLOSE_LONG,
            exchange=Exchange("aster"),
            symbol=Symbol("BTCUSDT"),
            side=Side.SHORT,
            order_type="market",
            quantity=Quantity(Decimal("0.1")),
            limit_price=None,
            position_id=PositionId("pos-1"),
            created_at=T0,
            reference_price=Price(Decimal("101.123456789012345678")),
        )
        model = order_to_model(order)
        assert model.reference_price == Decimal("101.123456789012345678")
        # Full 18dp, so (fill - reference) subtracts without rounding drift.
        assert model_to_order(model).reference_price == order.reference_price

    def test_null_stays_null_rather_than_becoming_zero(self) -> None:
        """A row written before this column existed is unknown, not free."""
        model = order_to_model(_fresh_pending())
        model.reference_price = None
        assert model_to_order(model).reference_price is None
