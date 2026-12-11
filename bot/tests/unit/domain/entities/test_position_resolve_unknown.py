"""Tests for Position.resolve_unknown_to_failed."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason, PositionState
from bot.domain.errors import InvalidPositionTransitionError
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol


ANCHOR = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


def _pair() -> ExchangePair:
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _unknown_position() -> Position:
    p = Position.new(symbol=Symbol("BTCUSDT"), pair=_pair())
    p.mark_unknown(occurred_at=ANCHOR)
    return p


class TestResolveUnknownToFailed:
    def test_happy_path_unknown_to_failed(self) -> None:
        p = _unknown_position()
        assert p.state is PositionState.UNKNOWN

        p.resolve_unknown_to_failed(occurred_at=ANCHOR, reason="all orders terminal without fills")
        assert p.state is PositionState.FAILED
        assert p.closed_at == ANCHOR

    def test_cannot_resolve_from_pending(self) -> None:
        p = Position.new(symbol=Symbol("BTCUSDT"), pair=_pair())
        with pytest.raises(InvalidPositionTransitionError):
            p.resolve_unknown_to_failed(occurred_at=ANCHOR, reason="x")

    def test_cannot_resolve_from_open(self) -> None:
        p = Position.new(symbol=Symbol("BTCUSDT"), pair=_pair())
        p.open(
            long_fill=LegFill(
                exchange="aster",
                side=Side.LONG,
                quantity=Quantity(Decimal("0.1")),
                price=Price.of("60000"),
            ),
            short_fill=LegFill(
                exchange="binance",
                side=Side.SHORT,
                quantity=Quantity(Decimal("-0.1")),
                price=Price.of("60010"),
            ),
            entry_slippage=SlippagePct.from_percent("-0.02"),
            occurred_at=ANCHOR,
        )
        with pytest.raises(InvalidPositionTransitionError):
            p.resolve_unknown_to_failed(occurred_at=ANCHOR, reason="x")

    def test_cannot_double_resolve(self) -> None:
        p = _unknown_position()
        p.resolve_unknown_to_failed(occurred_at=ANCHOR, reason="first")
        with pytest.raises(InvalidPositionTransitionError):
            p.resolve_unknown_to_failed(occurred_at=ANCHOR, reason="second")

    def test_cannot_resolve_from_closed(self) -> None:
        p = Position.new(symbol=Symbol("BTCUSDT"), pair=_pair())
        p.open(
            long_fill=LegFill(
                exchange="aster",
                side=Side.LONG,
                quantity=Quantity(Decimal("0.1")),
                price=Price.of("60000"),
            ),
            short_fill=LegFill(
                exchange="binance",
                side=Side.SHORT,
                quantity=Quantity(Decimal("-0.1")),
                price=Price.of("60010"),
            ),
            entry_slippage=SlippagePct.from_percent("-0.02"),
            occurred_at=ANCHOR,
        )
        p.close(
            long_exit_price=Price.of("60000"),
            short_exit_price=Price.of("60010"),
            reason=ExitReason.MANUAL,
            occurred_at=ANCHOR,
        )
        with pytest.raises(InvalidPositionTransitionError):
            p.resolve_unknown_to_failed(occurred_at=ANCHOR, reason="x")

    def test_resolve_preserves_reason_attribute(self) -> None:
        p = _unknown_position()
        p.resolve_unknown_to_failed(occurred_at=ANCHOR, reason="dangling leg")
        # resolution_reason is in-memory metadata for structlog; mapper does
        # not persist it.
        assert p._unknown_resolution_reason == "dangling leg"
