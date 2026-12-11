"""Dry_run's movements survive a restart, and idempotency with them."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.ports.simulated_transfers import IN_FLIGHT, SETTLED, SimulatedTransfer
from bot.infrastructure.persistence.repositories.sa_simulated_transfers import (
    SqlAlchemySimulatedTransferStore,
)


NOW = datetime(2026, 9, 13, 12, 0, tzinfo=UTC)


def _transfer(key: str = "kucoin-2026091312", *, latency_h: int = 1) -> SimulatedTransfer:
    return SimulatedTransfer(
        idempotency_key=key,
        source_venue="binance",
        dest_venue="kucoin",
        currency="USDT",
        sent=Decimal("361.50"),
        delivered=Decimal("360.00"),
        hops=1,
        planned_at=NOW,
        arrives_at=NOW + timedelta(hours=latency_h),
        symbol="ONGUSDT",
    )


class TestSimulatedTransfers:
    @pytest.mark.asyncio
    async def test_the_source_is_out_at_once_and_the_destination_waits(self, session_factory) -> None:
        async with session_factory() as session:
            store = SqlAlchemySimulatedTransferStore(session)
            await store.record(_transfer())

            in_air = await store.net_adjustments(NOW)
            landed = await store.net_adjustments(NOW + timedelta(hours=2))

        # Money on a rail cannot back a leg at either end.
        assert in_air["binance"] == Decimal("-361.50")
        assert "kucoin" not in in_air
        assert landed["kucoin"] == Decimal("360.00")

    @pytest.mark.asyncio
    async def test_movements_before_the_epoch_are_inside_the_seed(self, session_factory) -> None:
        """A re-seed sets a new capital epoch."""
        async with session_factory() as session:
            store = SqlAlchemySimulatedTransferStore(session)
            await store.record(_transfer("old-2026091300"))
            later = replace(
                _transfer("new-2026091400"),
                planned_at=NOW + timedelta(days=1),
                arrives_at=NOW + timedelta(days=1, hours=1),
            )
            await store.record(later)
            at = NOW + timedelta(days=2)

            everything = await store.net_adjustments(at)
            since_epoch = await store.net_adjustments(at, since=NOW + timedelta(hours=12))

        assert everything["binance"] == Decimal("-723.00")
        assert everything["kucoin"] == Decimal("720.00")
        assert since_epoch["binance"] == Decimal("-361.50")
        assert since_epoch["kucoin"] == Decimal("360.00")

    @pytest.mark.asyncio
    async def test_the_same_key_cannot_move_money_twice(self, session_factory) -> None:
        """Idempotency is the bot's contract across restarts, not a cache that a new process starts
        empty.
        """
        async with session_factory() as session:
            store = SqlAlchemySimulatedTransferStore(session)
            first = await store.record(_transfer())
            second = await store.record(_transfer())

            adjustments = await store.net_adjustments(NOW)

        assert first is True
        assert second is False
        assert adjustments["binance"] == Decimal("-361.50")

    @pytest.mark.asyncio
    async def test_a_request_is_closed_by_any_of_its_legs(self, session_factory) -> None:
        """A multi-source plan writes ``<key>:0``, ``<key>:1``; a bare key is what rows written before
        the legs were indexed carry.
        """
        async with session_factory() as session:
            store = SqlAlchemySimulatedTransferStore(session)
            await store.record(_transfer("bot-fund:kucoin:2026091512:0"))
            await store.record(_transfer("bot-fund:hyperliquid:2026091513"))

            indexed = await store.has_movements("bot-fund:kucoin:2026091512")
            legacy = await store.has_movements("bot-fund:hyperliquid:2026091513")
            untouched = await store.has_movements("bot-fund:bitget:2026091512")

        assert indexed is True
        assert legacy is True
        assert untouched is False

    @pytest.mark.asyncio
    async def test_settling_marks_what_has_arrived(self, session_factory) -> None:
        async with session_factory() as session:
            store = SqlAlchemySimulatedTransferStore(session)
            await store.record(_transfer("early", latency_h=1))
            await store.record(_transfer("late", latency_h=6))

            settled = await store.settle_due(NOW + timedelta(hours=2))
            states = await self._states(session)

        assert settled == 1
        assert states == {"early": SETTLED, "late": IN_FLIGHT}

    @staticmethod
    async def _states(session) -> dict[str, str]:
        from sqlalchemy import text

        rows = (await session.execute(text("SELECT idempotency_key, state FROM simulated_transfers"))).all()
        return {r.idempotency_key: r.state for r in rows}
