"""Tests for FeeSource provenance on Order entity (v8)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.domain.entities.order import Order
from bot.domain.entities.order_types import (
    FeeSource,
    LegRole,
    OrderId,
    OrderState,
)
from bot.domain.entities.position_types import PositionId
from bot.domain.errors import InvalidPositionTransitionError
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


_NOW = datetime(2026, 4, 27, 12, 0, tzinfo=UTC)


def _new_order() -> Order:
    return Order(
        id=OrderId.generate(),
        client_order_id="test-client-1",
        position_id=PositionId.generate(),
        leg_role=LegRole.OPEN_LONG,
        exchange=Exchange("binance"),
        symbol=Symbol("BTCUSDT"),
        side=Side.LONG,
        order_type="market",
        quantity=Quantity(Decimal("1")),
        limit_price=None,
        state=OrderState.PENDING,
        created_at=_NOW,
    )


class TestInitialFeeSource:
    def test_pending_order_starts_unknown(self) -> None:
        o = _new_order()
        assert o.fees_source is FeeSource.UNKNOWN
        assert o.fees_paid == Money.zero()


class TestMarkFilled:
    def test_zero_fees_no_source_stays_unknown(self) -> None:
        o = _new_order()
        o.mark_filled(
            exchange_order_id="exch-1",
            fill_price=Price.of("100"),
            filled_quantity=Quantity(Decimal("1")),
            fees_paid=Money.zero(),
            occurred_at=_NOW,
        )
        assert o.fees_source is FeeSource.UNKNOWN, "zero fees with no explicit source = UNKNOWN"

    def test_nonzero_fees_no_source_inferred_inline(self) -> None:
        """If the gateway returned positive fees inline, infer INLINE
        - exchange echoed them in the place_order response.
        """
        o = _new_order()
        o.mark_filled(
            exchange_order_id="exch-1",
            fill_price=Price.of("100"),
            filled_quantity=Quantity(Decimal("1")),
            fees_paid=Money(Decimal("0.05")),
            occurred_at=_NOW,
        )
        assert o.fees_source is FeeSource.INLINE
        assert o.fees_paid.amount == Decimal("0.05")

    def test_explicit_default_source(self) -> None:
        o = _new_order()
        o.mark_filled(
            exchange_order_id="exch-1",
            fill_price=Price.of("100"),
            filled_quantity=Quantity(Decimal("1")),
            fees_paid=Money(Decimal("0.05")),
            occurred_at=_NOW,
            fees_source=FeeSource.DEFAULT,
        )
        assert o.fees_source is FeeSource.DEFAULT

    def test_explicit_exchange_source_rejected(self) -> None:
        """EXCHANGE is reserved for apply_reconciled_fees, not mark_filled."""
        o = _new_order()
        with pytest.raises(ValueError, match=r"EXCHANGE.*reconciled"):
            o.mark_filled(
                exchange_order_id="exch-1",
                fill_price=Price.of("100"),
                filled_quantity=Quantity(Decimal("1")),
                fees_paid=Money(Decimal("0.05")),
                occurred_at=_NOW,
                fees_source=FeeSource.EXCHANGE,
            )


class TestApplyReconciledFees:
    def _filled_order(self, source: FeeSource = FeeSource.UNKNOWN) -> Order:
        o = _new_order()
        o.mark_filled(
            exchange_order_id="exch-1",
            fill_price=Price.of("100"),
            filled_quantity=Quantity(Decimal("1")),
            fees_paid=Money.zero() if source is FeeSource.UNKNOWN else Money(Decimal("0.04")),
            occurred_at=_NOW,
            fees_source=source,
        )
        return o

    def test_unknown_overwritten_by_exchange(self) -> None:
        o = self._filled_order(FeeSource.UNKNOWN)
        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.0517")),
            source=FeeSource.EXCHANGE,
            occurred_at=_NOW,
        )
        assert applied is True
        assert o.fees_paid.amount == Decimal("0.0517")
        assert o.fees_source is FeeSource.EXCHANGE

    def test_default_overwritten_by_exchange(self) -> None:
        o = self._filled_order(FeeSource.DEFAULT)
        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.0517")),
            source=FeeSource.EXCHANGE,
            occurred_at=_NOW,
        )
        assert applied is True
        assert o.fees_source is FeeSource.EXCHANGE

    def test_inline_overwritten_by_exchange(self) -> None:
        """INLINE fees may be incomplete (partial fills) - EXCHANGE wins."""
        o = self._filled_order(FeeSource.INLINE)
        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.0517")),
            source=FeeSource.EXCHANGE,
            occurred_at=_NOW,
        )
        assert applied is True
        assert o.fees_paid.amount == Decimal("0.0517")
        assert o.fees_source is FeeSource.EXCHANGE

    def test_inline_not_overwritten_by_default(self) -> None:
        """An inline value is more authoritative than a default estimate."""
        o = self._filled_order(FeeSource.INLINE)
        original = o.fees_paid
        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.99")),
            source=FeeSource.DEFAULT,
            occurred_at=_NOW,
        )
        assert applied is False
        assert o.fees_paid == original
        assert o.fees_source is FeeSource.INLINE

    def test_inline_zero_overwritten_by_default(self) -> None:
        """INLINE with amount==0 carries no info; DEFAULT estimate wins."""
        o = _new_order()
        o.mark_filled(
            exchange_order_id="exch-1",
            fill_price=Price.of("100"),
            filled_quantity=Quantity(Decimal("1")),
            fees_paid=Money.zero(),
            occurred_at=_NOW,
            fees_source=FeeSource.INLINE,
        )
        assert o.fees_source is FeeSource.INLINE
        assert o.fees_paid.amount == Decimal("0")

        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.05")),
            source=FeeSource.DEFAULT,
            occurred_at=_NOW,
        )
        assert applied is True
        assert o.fees_source is FeeSource.DEFAULT
        assert o.fees_paid.amount == Decimal("0.05")

    def test_inline_zero_overwritten_by_exchange(self) -> None:
        """INLINE-zero is overwritten by EXCHANGE too - same logic as DEFAULT."""
        o = _new_order()
        o.mark_filled(
            exchange_order_id="exch-1",
            fill_price=Price.of("100"),
            filled_quantity=Quantity(Decimal("1")),
            fees_paid=Money.zero(),
            occurred_at=_NOW,
            fees_source=FeeSource.INLINE,
        )

        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.0517")),
            source=FeeSource.EXCHANGE,
            occurred_at=_NOW,
        )
        assert applied is True
        assert o.fees_source is FeeSource.EXCHANGE
        assert o.fees_paid.amount == Decimal("0.0517")

    def test_inline_nonzero_still_not_overwritten_by_default(self) -> None:
        """Regression: positive INLINE remains authoritative over DEFAULT."""
        o = _new_order()
        o.mark_filled(
            exchange_order_id="exch-1",
            fill_price=Price.of("100"),
            filled_quantity=Quantity(Decimal("1")),
            fees_paid=Money(Decimal("0.04")),
            occurred_at=_NOW,
            fees_source=FeeSource.INLINE,
        )

        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.99")),
            source=FeeSource.DEFAULT,
            occurred_at=_NOW,
        )
        assert applied is False
        assert o.fees_source is FeeSource.INLINE
        assert o.fees_paid.amount == Decimal("0.04")

    def test_exchange_never_overwritten(self) -> None:
        """Once EXCHANGE, always EXCHANGE - including by a second EXCHANGE call."""
        o = self._filled_order(FeeSource.UNKNOWN)
        o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.05")),
            source=FeeSource.EXCHANGE,
            occurred_at=_NOW,
        )
        # Second reconciliation attempt - must not overwrite.
        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.99")),
            source=FeeSource.EXCHANGE,
            occurred_at=_NOW,
        )
        assert applied is False
        assert o.fees_paid.amount == Decimal("0.05")

    def test_invalid_source_rejected(self) -> None:
        o = self._filled_order(FeeSource.UNKNOWN)
        with pytest.raises(ValueError):
            o.apply_reconciled_fees(
                fees_paid=Money(Decimal("0.05")),
                source=FeeSource.INLINE,  # not allowed for reconciler
                occurred_at=_NOW,
            )
        with pytest.raises(ValueError):
            o.apply_reconciled_fees(
                fees_paid=Money(Decimal("0.05")),
                source=FeeSource.UNKNOWN,
                occurred_at=_NOW,
            )

    def test_unfilled_order_cannot_be_reconciled(self) -> None:
        o = _new_order()  # PENDING
        with pytest.raises(InvalidPositionTransitionError):
            o.apply_reconciled_fees(
                fees_paid=Money(Decimal("0.05")),
                source=FeeSource.EXCHANGE,
                occurred_at=_NOW,
            )

    def test_partial_order_can_be_reconciled(self) -> None:
        o = _new_order()
        o.mark_filled(  # First state machine into SUBMITTED would normally happen
            exchange_order_id="x",
            fill_price=Price.of("100"),
            filled_quantity=Quantity(Decimal("1")),
            fees_paid=Money.zero(),
            occurred_at=_NOW,
        )
        # cheat to PARTIAL via slot (simulating partial-fill path)
        o._state = OrderState.PARTIAL
        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.04")),
            source=FeeSource.EXCHANGE,
            occurred_at=_NOW,
        )
        assert applied is True
        assert o.fees_source is FeeSource.EXCHANGE


class TestExchangeZeroIsNotAuthoritative:
    """A zero fee carries no information - not even from the exchange."""

    def _order_with_exchange_zero(self) -> Order:
        o = _new_order()
        o.mark_filled(
            exchange_order_id="exch-1",
            fill_price=Price.of("100"),
            filled_quantity=Quantity(Decimal("1")),
            fees_paid=Money.zero(),
            occurred_at=_NOW,
            fees_source=FeeSource.UNKNOWN,
        )
        o.apply_reconciled_fees(fees_paid=Money.zero(), source=FeeSource.EXCHANGE, occurred_at=_NOW)
        assert o.fees_source is FeeSource.EXCHANGE
        assert o.fees_paid.amount == Decimal("0")
        return o

    def test_exchange_zero_is_replaced_by_a_real_exchange_value(self) -> None:
        o = self._order_with_exchange_zero()

        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.3652")),
            source=FeeSource.EXCHANGE,
            occurred_at=_NOW,
        )

        assert applied is True
        assert o.fees_paid.amount == Decimal("0.3652")

    def test_exchange_zero_is_replaced_by_a_default_estimate(self) -> None:
        o = self._order_with_exchange_zero()

        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.055")),
            source=FeeSource.DEFAULT,
            occurred_at=_NOW,
        )

        assert applied is True
        assert o.fees_paid.amount == Decimal("0.055")
        assert o.fees_source is FeeSource.DEFAULT

    def test_a_real_exchange_value_still_wins_over_everything(self) -> None:
        # The guard must stay narrow: only ZERO loses its authority.
        o = self._order_with_exchange_zero()
        o.apply_reconciled_fees(fees_paid=Money(Decimal("0.3652")), source=FeeSource.EXCHANGE, occurred_at=_NOW)

        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.99")),
            source=FeeSource.EXCHANGE,
            occurred_at=_NOW,
        )

        assert applied is False
        assert o.fees_paid.amount == Decimal("0.3652")


class TestSameValueIsNotReapplied:
    """A sweep that finds nothing new must not look like a change."""

    def _order_with_default(self) -> Order:
        o = _new_order()
        o.mark_filled(
            exchange_order_id="exch-1",
            fill_price=Price.of("100"),
            filled_quantity=Quantity(Decimal("1")),
            fees_paid=Money.zero(),
            occurred_at=_NOW,
            fees_source=FeeSource.UNKNOWN,
        )
        assert o.apply_reconciled_fees(fees_paid=Money(Decimal("0.05")), source=FeeSource.DEFAULT, occurred_at=_NOW)
        return o

    def test_same_default_estimate_again_is_a_no_op(self) -> None:
        o = self._order_with_default()
        before = o.updated_at
        later = datetime(2026, 9, 10, 12, 5, tzinfo=UTC)

        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.05")), source=FeeSource.DEFAULT, occurred_at=later
        )

        assert applied is False
        assert o.updated_at == before
        assert o.fees_source is FeeSource.DEFAULT

    def test_a_different_default_estimate_still_lands(self) -> None:
        # The configured rate changed between sweeps: a new number is a change.
        o = self._order_with_default()

        applied = o.apply_reconciled_fees(fees_paid=Money(Decimal("0.06")), source=FeeSource.DEFAULT, occurred_at=_NOW)

        assert applied is True
        assert o.fees_paid.amount == Decimal("0.06")

    def test_same_amount_from_the_exchange_upgrades_provenance(self) -> None:
        o = self._order_with_default()

        applied = o.apply_reconciled_fees(
            fees_paid=Money(Decimal("0.05")), source=FeeSource.EXCHANGE, occurred_at=_NOW
        )

        assert applied is True
        assert o.fees_source is FeeSource.EXCHANGE
