"""Tests for the Position aggregate root."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import (
    ExitReason,
    PositionId,
    PositionState,
)
from bot.domain.errors import (
    InvalidPositionTransitionError,
    InvalidQuantityError,
    PositionAlreadyClosedError,
)
from bot.domain.events.position_events import (
    BasisDiverged,
    FundingAccrued,
    PositionClosed,
    PositionOpened,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.tests.unit.domain.entities._builders import (
    FROZEN_TIME,
    make_entry_slippage,
    make_long_fill,
    make_pair,
    make_position,
    make_short_fill,
)


# Construction


class TestConstruction:
    def test_factory_creates_pending_position(self):
        pos = make_position()
        assert pos.state is PositionState.PENDING
        assert not pos.is_open
        assert not pos.is_closed
        assert pos.opened_at is None
        assert pos.closed_at is None

    def test_each_factory_call_gets_unique_id(self):
        a = make_position()
        b = make_position()
        assert a.id != b.id

    def test_explicit_id_is_respected(self):
        pid = PositionId("fixed-id")
        from bot.domain.value_objects.symbol import Symbol

        pos = Position(id=pid, symbol=Symbol("BTCUSDT"), pair=make_pair())
        assert pos.id == pid


# open


class TestOpen:
    def test_valid_open_transitions_to_open(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        assert pos.state is PositionState.OPEN
        assert pos.is_open
        assert pos.opened_at == FROZEN_TIME

    def test_open_records_both_legs(self):
        pos = make_position()
        long_fill = make_long_fill(qty="0.5", price="60000")
        short_fill = make_short_fill(qty="-0.5", price="60020")
        pos.open(
            long_fill=long_fill,
            short_fill=short_fill,
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        assert pos.long_leg == long_fill
        assert pos.short_leg == short_fill

    def test_open_emits_position_opened_event(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        events = pos.pull_events()
        assert len(events) == 1
        assert isinstance(events[0], PositionOpened)
        assert events[0].position_id == pos.id.value
        assert events[0].occurred_at == FROZEN_TIME

    def test_open_from_open_is_rejected(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        with pytest.raises(InvalidPositionTransitionError):
            pos.open(
                long_fill=make_long_fill(),
                short_fill=make_short_fill(),
                entry_slippage=make_entry_slippage(),
                occurred_at=FROZEN_TIME,
            )

    def test_wrong_side_on_long_leg_is_rejected(self):
        """LegFill invariant catches this before Position does - we test that LegFill itself is what
        enforces the side/quantity consistency.
        """
        with pytest.raises(InvalidQuantityError):
            LegFill(
                exchange="aster",
                side=Side.LONG,
                quantity=Quantity(Decimal("-0.1")),  # short qty on LONG leg
                price=Price.of("60000"),
            )

    def test_wrong_exchange_on_long_leg_is_rejected(self):
        pos = make_position()  # aster long, binance short
        with pytest.raises(InvalidPositionTransitionError, match="long_fill"):
            pos.open(
                long_fill=make_long_fill(exchange="lighter"),  # wrong!
                short_fill=make_short_fill(),
                entry_slippage=make_entry_slippage(),
                occurred_at=FROZEN_TIME,
            )

    def test_wrong_exchange_on_short_leg_is_rejected(self):
        pos = make_position()
        with pytest.raises(InvalidPositionTransitionError, match="short_fill"):
            pos.open(
                long_fill=make_long_fill(),
                short_fill=make_short_fill(exchange="okx"),  # wrong!
                entry_slippage=make_entry_slippage(),
                occurred_at=FROZEN_TIME,
            )

    def test_quantity_imbalance_is_rejected(self):
        """Hedge requires equal absolute quantities on both legs."""
        pos = make_position()
        with pytest.raises(InvalidQuantityError, match="hedge imbalance"):
            pos.open(
                long_fill=make_long_fill(qty="0.5"),
                short_fill=make_short_fill(qty="-0.3"),  # different!
                entry_slippage=make_entry_slippage(),
                occurred_at=FROZEN_TIME,
            )


# accrue_funding


class TestAccrueFunding:
    def _open_position(self) -> Position:
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.pull_events()  # discard
        return pos

    def test_accrue_on_pending_rejected(self):
        pos = make_position()
        with pytest.raises(InvalidPositionTransitionError):
            pos.accrue_funding(
                exchange="binance",
                amount=Money.usd("1"),
                occurred_at=FROZEN_TIME,
            )

    def test_accrue_on_closed_rejected(self):
        pos = self._open_position()
        pos.close(
            long_exit_price=Price.of("60050"),
            short_exit_price=Price.of("60060"),
            reason=ExitReason.MANUAL,
            occurred_at=FROZEN_TIME + timedelta(hours=1),
        )
        with pytest.raises(InvalidPositionTransitionError):
            pos.accrue_funding(
                exchange="binance",
                amount=Money.usd("1"),
                occurred_at=FROZEN_TIME + timedelta(hours=2),
            )

    def test_multiple_accruals_sum(self):
        pos = self._open_position()
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("2.5"),
            occurred_at=FROZEN_TIME,
        )
        pos.accrue_funding(
            exchange="aster",
            amount=Money.usd("-0.5"),
            occurred_at=FROZEN_TIME,
        )
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("1.0"),
            occurred_at=FROZEN_TIME,
        )
        assert pos.funding_received.amount == Decimal("3.0")

    def test_each_accrual_emits_event(self):
        pos = self._open_position()
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("1"),
            occurred_at=FROZEN_TIME,
        )
        events = pos.pull_events()
        assert len(events) == 1
        evt = events[0]
        assert isinstance(evt, FundingAccrued)
        assert evt.exchange == "binance"
        assert evt.amount.amount == Decimal(1)


# record_basis_divergence


class TestBasisDivergence:
    def test_emits_event_when_open(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.pull_events()
        pos.record_basis_divergence(
            current_basis=SlippagePct.from_percent("-2.5"),
            threshold=SlippagePct.from_percent("-2.0"),
            occurred_at=FROZEN_TIME + timedelta(minutes=10),
        )
        events = pos.pull_events()
        assert len(events) == 1
        assert isinstance(events[0], BasisDiverged)

    def test_not_emitted_when_pending(self):
        pos = make_position()
        with pytest.raises(InvalidPositionTransitionError):
            pos.record_basis_divergence(
                current_basis=SlippagePct.from_percent("-2.5"),
                threshold=SlippagePct.from_percent("-2.0"),
                occurred_at=FROZEN_TIME,
            )

    def test_does_not_change_state(self):
        """Divergence is a signal; the exit policy decides whether to close."""
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.record_basis_divergence(
            current_basis=SlippagePct.from_percent("-2.5"),
            threshold=SlippagePct.from_percent("-2.0"),
            occurred_at=FROZEN_TIME,
        )
        assert pos.state is PositionState.OPEN


# close


class TestClose:
    def _open_position(self) -> Position:
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(price="60000"),
            short_fill=make_short_fill(price="60000"),  # symmetric entry
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.pull_events()
        return pos

    def test_close_transitions_to_closed(self):
        pos = self._open_position()
        pos.close(
            long_exit_price=Price.of("60100"),
            short_exit_price=Price.of("60100"),
            reason=ExitReason.SPREAD_DECAYED,
            occurred_at=FROZEN_TIME + timedelta(hours=5),
        )
        assert pos.state is PositionState.CLOSED
        assert pos.is_closed
        assert pos.close_reason is ExitReason.SPREAD_DECAYED

    def test_close_pending_rejected(self):
        pos = make_position()
        with pytest.raises(InvalidPositionTransitionError):
            pos.close(
                long_exit_price=Price.of("60100"),
                short_exit_price=Price.of("60100"),
                reason=ExitReason.MANUAL,
                occurred_at=FROZEN_TIME,
            )

    def test_close_twice_rejected(self):
        pos = self._open_position()
        pos.close(
            long_exit_price=Price.of("60100"),
            short_exit_price=Price.of("60100"),
            reason=ExitReason.MANUAL,
            occurred_at=FROZEN_TIME + timedelta(hours=1),
        )
        with pytest.raises(PositionAlreadyClosedError):
            pos.close(
                long_exit_price=Price.of("60200"),
                short_exit_price=Price.of("60200"),
                reason=ExitReason.MANUAL,
                occurred_at=FROZEN_TIME + timedelta(hours=2),
            )

    def test_close_before_open_time_rejected(self):
        pos = self._open_position()
        with pytest.raises(InvalidPositionTransitionError, match="earlier time"):
            pos.close(
                long_exit_price=Price.of("60100"),
                short_exit_price=Price.of("60100"),
                reason=ExitReason.MANUAL,
                occurred_at=FROZEN_TIME - timedelta(hours=1),
            )

    def test_close_emits_event_with_pnl(self):
        pos = self._open_position()
        # Long 0.1 @ 60000, Short 0.1 @ 60000 Close long @ 60100, short @ 60100:
        # long earns +10, short loses -10 => 0
        pos.close(
            long_exit_price=Price.of("60100"),
            short_exit_price=Price.of("60100"),
            reason=ExitReason.MANUAL,
            occurred_at=FROZEN_TIME + timedelta(hours=1),
        )
        events = pos.pull_events()
        assert len(events) == 1
        evt = events[0]
        assert isinstance(evt, PositionClosed)
        assert evt.realized_pnl.amount == Decimal(0)


# realized_pnl


class TestRealizedPnL:
    def test_zero_when_not_closed(self):
        pos = make_position()
        assert pos.realized_pnl().amount == Decimal(0)

    def test_symmetric_price_movement_is_zero_basis_pnl(self):
        """Delta-neutral: long +10%, short -10% (from their respective entries) yields zero basis PnL
        on the hedge.
        """
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(qty="1", price="100"),
            short_fill=make_short_fill(qty="-1", price="100"),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.close(
            long_exit_price=Price.of("110"),
            short_exit_price=Price.of("110"),
            reason=ExitReason.MANUAL,
            occurred_at=FROZEN_TIME + timedelta(hours=1),
        )
        assert pos.realized_pnl().amount == Decimal(0)

    def test_long_side_wins(self):
        """Long +5, short flat => +5 per unit."""
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(qty="2", price="100"),
            short_fill=make_short_fill(qty="-2", price="100"),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.close(
            long_exit_price=Price.of("105"),
            short_exit_price=Price.of("100"),
            reason=ExitReason.MANUAL,
            occurred_at=FROZEN_TIME + timedelta(hours=1),
        )
        # (105 - 100) * 2 + (100 - 100) * 2 = 10
        assert pos.realized_pnl().amount == Decimal(10)

    def test_funding_adds_to_pnl(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(qty="1", price="100"),
            short_fill=make_short_fill(qty="-1", price="100"),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("3.5"),
            occurred_at=FROZEN_TIME,
        )
        pos.close(
            long_exit_price=Price.of("100"),
            short_exit_price=Price.of("100"),
            reason=ExitReason.SPREAD_DECAYED,
            occurred_at=FROZEN_TIME + timedelta(hours=1),
        )
        assert pos.realized_pnl().amount == Decimal("3.5")


# hold_duration_hours


class TestHoldDuration:
    def test_zero_when_not_opened(self):
        pos = make_position()
        assert pos.hold_duration_hours(now=FROZEN_TIME) == Decimal(0)

    def test_uses_now_for_open_positions(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        h = pos.hold_duration_hours(now=FROZEN_TIME + timedelta(hours=3))
        assert h == Decimal(3)

    def test_uses_closed_at_for_closed_positions(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.close(
            long_exit_price=Price.of("60000"),
            short_exit_price=Price.of("60000"),
            reason=ExitReason.MANUAL,
            occurred_at=FROZEN_TIME + timedelta(hours=5),
        )
        # `now` shouldn't matter once closed
        assert pos.hold_duration_hours(now=FROZEN_TIME + timedelta(days=99)) == Decimal(5)


# mark_failed


class TestMarkFailed:
    def test_pending_to_failed(self):
        pos = make_position()
        pos.mark_failed(occurred_at=FROZEN_TIME)
        assert pos.state is PositionState.FAILED

    def test_cannot_fail_open_position(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        with pytest.raises(InvalidPositionTransitionError):
            pos.mark_failed(occurred_at=FROZEN_TIME)


# mark_unknown


class TestMarkUnknown:
    def test_pending_to_unknown(self):
        pos = make_position()
        pos.mark_unknown(occurred_at=FROZEN_TIME)
        assert pos.state is PositionState.UNKNOWN
        assert pos.closed_at == FROZEN_TIME

    def test_cannot_mark_unknown_from_open(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        with pytest.raises(InvalidPositionTransitionError):
            pos.mark_unknown(occurred_at=FROZEN_TIME)

    def test_cannot_mark_unknown_from_failed(self):
        pos = make_position()
        pos.mark_failed(occurred_at=FROZEN_TIME)
        with pytest.raises(InvalidPositionTransitionError):
            pos.mark_unknown(occurred_at=FROZEN_TIME)

    def test_cannot_mark_unknown_twice(self):
        pos = make_position()
        pos.mark_unknown(occurred_at=FROZEN_TIME)
        with pytest.raises(InvalidPositionTransitionError):
            pos.mark_unknown(occurred_at=FROZEN_TIME)

    def test_unknown_is_distinct_from_failed(self):
        """UNKNOWN and FAILED are DIFFERENT terminal reasons."""
        u = make_position()
        u.mark_unknown(occurred_at=FROZEN_TIME)

        f = make_position()
        f.mark_failed(occurred_at=FROZEN_TIME)

        assert u.state is PositionState.UNKNOWN
        assert f.state is PositionState.FAILED
        assert u.state is not f.state


# pull_events() semantics


class TestPullEvents:
    def test_events_accumulate_until_pulled(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("1"),
            occurred_at=FROZEN_TIME,
        )
        events = pos.pull_events()
        assert len(events) == 2

    def test_pull_clears_list(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(),
            short_fill=make_short_fill(),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.pull_events()
        assert pos.pull_events() == []


# Identity semantics


class TestIdentity:
    def test_positions_equal_by_id(self):
        from bot.domain.value_objects.symbol import Symbol

        pid = PositionId("same")
        a = Position(id=pid, symbol=Symbol("BTC"), pair=make_pair())
        b = Position(id=pid, symbol=Symbol("ETH"), pair=make_pair())  # different symbol!
        assert a == b  # identity, not value
        assert hash(a) == hash(b)

    def test_positions_differ_by_id(self):
        a = make_position()
        b = make_position()
        assert a != b

    def test_not_equal_to_random_object(self):
        pos = make_position()
        assert pos != "not a position"
