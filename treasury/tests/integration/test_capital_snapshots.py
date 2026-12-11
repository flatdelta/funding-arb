"""The coordinator's capital projection lands at rest."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text

from treasury.domain.capital import CapitalSnapshot, VenueCapital
from treasury.infrastructure.persistence.repositories.capital_snapshots import (
    CapitalSnapshotRecorder,
)


T0 = datetime(2026, 8, 4, 20, 0, tzinfo=UTC)


def _snapshot() -> CapitalSnapshot:
    return CapitalSnapshot(
        total_capital=Decimal("1500"),
        venues=(
            VenueCapital(
                venue="binance",
                total=Decimal("1000"),
                currency="USDT",
                in_margin=Decimal("200"),
                protected_buffer=Decimal("50"),
                reserved=Decimal("100"),
                in_flight_out=Decimal("25"),
            ),
            VenueCapital(venue="aster", total=Decimal("500"), currency="USDT", degraded=True),
        ),
    )


class TestCapitalSnapshotRecorder:
    @pytest.mark.asyncio
    async def test_one_row_per_venue_with_reservable_denormalised(self, session_factory):
        recorder = CapitalSnapshotRecorder(session_factory)

        await recorder.record(_snapshot(), at=T0)

        async with session_factory() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT venue, currency, total, reservable, degraded, created_at "
                        "FROM treasury_capital_snapshots ORDER BY venue"
                    )
                )
            ).fetchall()
        assert [(r.venue, r.currency) for r in rows] == [("aster", "USDT"), ("binance", "USDT")]
        by_venue = {r.venue: r for r in rows}
        # binance: 1000 - 200 margin - 50 buffer - 100 reserved - 25 in flight
        assert by_venue["binance"].reservable == Decimal("625")
        assert by_venue["aster"].degraded is True
        assert all(r.created_at == T0 for r in rows)

    @pytest.mark.asyncio
    async def test_the_api_view_reads_the_same_rows(self, session_factory):
        recorder = CapitalSnapshotRecorder(session_factory)
        await recorder.record(_snapshot(), at=T0)

        async with session_factory() as session:
            rows = (
                await session.execute(text("SELECT venue, reservable FROM v_api_treasury_capital ORDER BY venue"))
            ).fetchall()
        assert [r.venue for r in rows] == ["aster", "binance"]

    @pytest.mark.asyncio
    async def test_empty_snapshot_writes_nothing(self, session_factory):
        recorder = CapitalSnapshotRecorder(session_factory)
        await recorder.record(CapitalSnapshot(total_capital=Decimal(0), venues=()), at=T0)

        async with session_factory() as session:
            n = (await session.execute(text("SELECT count(*) FROM treasury_capital_snapshots"))).scalar()
        assert n == 0
