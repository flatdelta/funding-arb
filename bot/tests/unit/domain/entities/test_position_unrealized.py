"""Tests for Position.unrealized_basis_pnl and unrealized_net_pnl."""

from __future__ import annotations

from decimal import Decimal

from bot.domain.value_objects.money import Money, Price
from bot.tests.unit.domain.entities._builders import (
    FROZEN_TIME,
    make_entry_slippage,
    make_long_fill,
    make_position,
    make_short_fill,
)


class TestUnrealizedBasisPnL:
    def test_zero_when_no_fills(self):
        # Construction-only position: no legs yet.
        pos = make_position()
        result = pos.unrealized_basis_pnl(
            long_current_price=Price.of("100"),
            short_current_price=Price.of("100"),
        )
        assert result.amount == Decimal(0)

    def test_symmetric_price_movement_is_zero(self):
        # Both legs +10% from their entries.
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(qty="1", price="100"),
            short_fill=make_short_fill(qty="-1", price="100"),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        result = pos.unrealized_basis_pnl(
            long_current_price=Price.of("110"),
            short_current_price=Price.of("110"),
        )
        assert result.amount == Decimal(0)

    def test_long_wins(self):
        # Long up 5, short flat.
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(qty="2", price="100"),
            short_fill=make_short_fill(qty="-2", price="100"),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        result = pos.unrealized_basis_pnl(
            long_current_price=Price.of("105"),
            short_current_price=Price.of("100"),
        )
        # (105 - 100) * 2 + (100 - 100) * 2 = 10
        assert result.amount == Decimal(10)

    def test_short_wins(self):
        # Short price drops -- short leg profits, long flat.
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(qty="2", price="100"),
            short_fill=make_short_fill(qty="-2", price="100"),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        result = pos.unrealized_basis_pnl(
            long_current_price=Price.of("100"),
            short_current_price=Price.of("95"),
        )
        # (100 - 100) * 2 + (100 - 95) * 2 = 10
        assert result.amount == Decimal(10)

    def test_basis_loss_rlsusdt_pattern(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(qty="100", price="1.00"),
            short_fill=make_short_fill(qty="-100", price="1.00"),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        # Long DROPS to 0.85 (loss), short stays at 1.00 (no gain).
        result = pos.unrealized_basis_pnl(
            long_current_price=Price.of("0.85"),
            short_current_price=Price.of("1.00"),
        )
        # (0.85 - 1.00) * 100 + (1.00 - 1.00) * 100 = -15
        assert result.amount == Decimal("-15.00")

    def test_matches_closed_basis_pnl(self):
        # Open, then close at the same prices we feed into the unrealised
        # method.
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(qty="3", price="50"),
            short_fill=make_short_fill(qty="-3", price="50"),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        long_now = Price.of("55")
        short_now = Price.of("52")
        unrealised = pos.unrealized_basis_pnl(
            long_current_price=long_now,
            short_current_price=short_now,
        )
        # Now close at exactly those prices.
        from datetime import timedelta

        from bot.domain.entities.position_types import ExitReason

        pos.close(
            long_exit_price=long_now,
            short_exit_price=short_now,
            reason=ExitReason.MANUAL,
            occurred_at=FROZEN_TIME + timedelta(hours=1),
        )
        assert unrealised.amount == pos.basis_pnl().amount


class TestUnrealizedNetPnL:
    def test_composition_law(self):
        pos = make_position()
        pos.open(
            long_fill=make_long_fill(qty="1", price="100"),
            short_fill=make_short_fill(qty="-1", price="100"),
            entry_slippage=make_entry_slippage(),
            occurred_at=FROZEN_TIME,
        )
        pos.accrue_funding(
            exchange="binance",
            amount=Money.usd("4.00"),
            occurred_at=FROZEN_TIME,
        )
        pos.record_fees(amount=Money.usd("1.50"), occurred_at=FROZEN_TIME)

        net = pos.unrealized_net_pnl(
            long_current_price=Price.of("103"),
            short_current_price=Price.of("100"),
        )
        # basis = (103-100)*1 + (100-100)*1 = 3 net = 3 + 4 - 1.5 = 5.5
        assert net.amount == Decimal("5.50")

    def test_zero_when_no_fills(self):
        pos = make_position()
        result = pos.unrealized_net_pnl(
            long_current_price=Price.of("100"),
            short_current_price=Price.of("100"),
        )
        assert result.amount == Decimal(0)
