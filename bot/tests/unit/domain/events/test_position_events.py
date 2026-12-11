"""Tests for domain event dataclasses."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.domain.events.base import DomainEvent
from bot.domain.events.position_events import (
    BasisDiverged,
    FundingAccrued,
    PositionClosed,
    PositionOpened,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)


T = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _pair() -> ExchangePair:
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


class TestPositionOpened:
    def test_construction(self):
        evt = PositionOpened(
            occurred_at=T,
            position_id="pos-1",
            symbol=Symbol("BTCUSDT"),
            pair=_pair(),
            long_entry_price=Price.of("60000"),
            short_entry_price=Price.of("60010"),
            long_quantity=Quantity(Decimal("0.1")),
            short_quantity=Quantity(Decimal("-0.1")),
            entry_slippage=SlippagePct.from_percent("-0.02"),
        )
        assert evt.occurred_at == T
        assert evt.position_id == "pos-1"

    def test_frozen(self):
        evt = PositionOpened(
            occurred_at=T,
            position_id="pos-1",
            symbol=Symbol("BTCUSDT"),
            pair=_pair(),
            long_entry_price=Price.of("60000"),
            short_entry_price=Price.of("60010"),
            long_quantity=Quantity(Decimal("0.1")),
            short_quantity=Quantity(Decimal("-0.1")),
            entry_slippage=SlippagePct.from_percent("-0.02"),
        )
        with pytest.raises(AttributeError):
            evt.position_id = "other"  # type: ignore[misc]

    def test_is_a_domain_event(self):
        evt = PositionOpened(
            occurred_at=T,
            position_id="pos-1",
            symbol=Symbol("BTC"),
            pair=_pair(),
            long_entry_price=Price.of("1"),
            short_entry_price=Price.of("1"),
            long_quantity=Quantity(Decimal("1")),
            short_quantity=Quantity(Decimal("-1")),
            entry_slippage=SlippagePct.zero(),
        )
        assert isinstance(evt, DomainEvent)


class TestPositionClosed:
    def test_stores_reason_as_string(self):
        """Reason is stored as string (not enum) so events are self-contained and don't break when enum
        values are added/removed.
        """
        # NOTE: basis + funding - fees must equal realized_pnl, per
        # PositionClosed.__post_init__ invariant.
        evt = PositionClosed(
            occurred_at=T,
            position_id="pos-1",
            symbol=Symbol("BTC"),
            reason="manual",
            long_exit_price=Price.of("60000"),
            short_exit_price=Price.of("60000"),
            basis_pnl=Money.zero(),
            funding_received=Money.usd("2"),
            fees_paid=Money.zero(),
            realized_pnl=Money.usd("2"),
        )
        assert evt.reason == "manual"


class TestBasisDiverged:
    def test_stores_both_basis_and_threshold(self):
        evt = BasisDiverged(
            occurred_at=T,
            position_id="pos-1",
            symbol=Symbol("BTC"),
            current_basis=SlippagePct.from_percent("-2.5"),
            threshold=SlippagePct.from_percent("-2.0"),
        )
        assert evt.current_basis.as_percent == Decimal("-2.5")
        assert evt.threshold.as_percent == Decimal("-2.0")


class TestFundingAccrued:
    def test_positive_and_negative_amounts_both_allowed(self):
        """Receiving funding: positive."""
        recv = FundingAccrued(
            occurred_at=T,
            position_id="p",
            symbol=Symbol("X"),
            exchange="binance",
            amount=Money.usd("1.5"),
        )
        pay = FundingAccrued(
            occurred_at=T,
            position_id="p",
            symbol=Symbol("X"),
            exchange="aster",
            amount=Money.usd("-0.8"),
        )
        assert recv.amount.amount == Decimal("1.5")
        assert pay.amount.amount == Decimal("-0.8")
