"""Smoke coverage for LoggingSubscriber - dispatches PositionOpened / PositionClosed / FundingAccrued
domain events into structlog.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.domain.events.position_events import (
    FundingAccrued,
    PositionClosed,
    PositionOpened,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.events.subscribers import (
    LoggingSubscriber,
    TelegramEventSubscriber,
)


_PAIR = ExchangePair(
    long_exchange=Exchange("binance"),
    short_exchange=Exchange("aster"),
    dex_side=ExchangeKind.DEX,
)
_TS = datetime(2026, 5, 9, tzinfo=UTC)


@pytest.mark.asyncio
async def test_logging_subscriber_handles_position_opened() -> None:
    sub = LoggingSubscriber()
    await sub.handle(
        PositionOpened(
            occurred_at=_TS,
            position_id="p1",
            symbol=Symbol("BTCUSDT"),
            pair=_PAIR,
            long_entry_price=Price(Decimal("60000")),
            short_entry_price=Price(Decimal("60100")),
            long_quantity=Quantity(Decimal("0.01")),
            short_quantity=Quantity(Decimal("0.01")),
            entry_slippage=SlippagePct(Decimal("0.0001")),
        )
    )


@pytest.mark.asyncio
async def test_logging_subscriber_handles_position_closed() -> None:
    sub = LoggingSubscriber()
    await sub.handle(
        PositionClosed(
            occurred_at=_TS,
            position_id="p1",
            symbol=Symbol("BTCUSDT"),
            reason="manual",
            long_exit_price=Price(Decimal("60050")),
            short_exit_price=Price(Decimal("60150")),
            basis_pnl=Money(Decimal("12.34")),
            funding_received=Money(Decimal("5")),
            fees_paid=Money(Decimal("0.5")),
            realized_pnl=Money(Decimal("12.34") + Decimal("5") - Decimal("0.5")),
        )
    )


@pytest.mark.asyncio
async def test_logging_subscriber_handles_funding_accrued() -> None:
    sub = LoggingSubscriber()
    await sub.handle(
        FundingAccrued(
            occurred_at=_TS,
            position_id="p1",
            symbol=Symbol("BTCUSDT"),
            exchange="binance",
            amount=Money(Decimal("0.05")),
        )
    )


@pytest.mark.asyncio
async def test_telegram_event_subscriber_is_noop() -> None:
    """Per the docstring, TelegramEventSubscriber is a no-op kept for DI compat."""

    class _Notifier:
        async def send(self, *, severity, message: str) -> None:
            raise AssertionError("must not be invoked")

    sub = TelegramEventSubscriber(notifier=_Notifier())  # type: ignore[arg-type]
    await sub.handle(
        FundingAccrued(
            occurred_at=_TS,
            position_id="p1",
            symbol=Symbol("BTCUSDT"),
            exchange="binance",
            amount=Money(Decimal("0.05")),
        )
    )
