"""Shadow comparisons endpoint: reader, aggregation, wire."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.tests.trading_view.conftest import TEST_MODE
from api.trading_view.application.interactors.comparisons_queries import GetComparisonsInteractor
from api.trading_view.infrastructure.comparisons_reader import ComparisonsReader


_NOW = datetime.now(UTC)
_CLOSED = _NOW - timedelta(hours=2)


@pytest_asyncio.fixture(autouse=True)
async def _clean(session_factory: async_sessionmaker[AsyncSession]) -> None:
    # Raw-DDL table: not in Base.metadata, invisible to the harness's
    # mapped-tables truncation (same note as the recorder suite).
    async with session_factory() as session:
        await session.execute(text("DELETE FROM mirror_comparisons"))
        await session.commit()


async def _seed(
    sf: async_sessionmaker[AsyncSession],
    pid: str,
    *,
    kind: str = "mirrored",
    late: bool = False,
    quality: str | None = None,
    closed: bool = True,
    unquotable: str | None = None,
    live_realized: str | None = "7.0",
    sim_realized: str | None = "10.0",
    fills: str | None = "0.5",
    d_funding: str | None = "0.4",
    d_fees: str | None = "-0.1",
) -> None:
    async with sf() as session:
        await session.execute(
            text(
                """
                INSERT INTO mirror_comparisons (
                    live_position_id, kind, symbol, long_exchange, short_exchange,
                    late, quality, unquotable_venue,
                    live_opened_at, live_closed_at, mirror_closed_at,
                    delta_confirm_sec, delta_notify_sec, delta_notify_close_sec,
                    delta_fill_open_long_usd, delta_fill_open_short_usd,
                    delta_fill_close_long_usd, delta_fill_close_short_usd,
                    delta_funding_usd, delta_fees_usd,
                    live_realized_usd, sim_realized_usd,
                    recorded_at, updated_at
                ) VALUES (
                    :pid, :kind, 'ACEUSDT', 'aster', 'binance',
                    :late, :quality, :unquotable,
                    :opened, :closed_at, :closed_at,
                    '4.0', '0.03', '0.02',
                    :fills, :fills, :fills, :fills,
                    :d_funding, :d_fees,
                    :live_realized, :sim_realized,
                    :now, :now
                )
                """
            ),
            {
                "pid": pid,
                "kind": kind,
                "late": late,
                "quality": quality,
                "unquotable": unquotable,
                "opened": _NOW - timedelta(days=1),
                "closed_at": _CLOSED if closed else None,
                "fills": None if late or fills is None else fills,
                "d_funding": d_funding,
                "d_fees": d_fees,
                "live_realized": live_realized,
                "sim_realized": sim_realized,
                "now": _NOW,
            },
        )
        await session.commit()


def _interactor(engine_registry: Any) -> GetComparisonsInteractor:
    return GetComparisonsInteractor(ComparisonsReader(engine_registry))


async def test_measured_rows_decompose_with_named_residual(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry: Any,
) -> None:
    await _seed(session_factory, "c-1")

    agg = await _interactor(engine_registry).execute(TEST_MODE, now=_NOW)

    assert (agg.closed_total, agg.measured) == (1, 1)
    assert agg.realized_gap_usd == Decimal("-3.0")  # 7 - 10
    assert agg.fills_usd == Decimal("2.0")  # 4 x 0.5
    assert agg.funding_usd == Decimal("0.4")
    assert agg.fees_usd == Decimal("-0.1")
    # gap = -(fills) - funding + fees + residual, residual explicit.
    explained = -agg.fills_usd - agg.funding_usd + agg.fees_usd
    assert explained + agg.residual_usd == agg.realized_gap_usd


async def test_late_and_quality_rows_are_listed_counted_and_excluded(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry: Any,
) -> None:
    await _seed(session_factory, "c-clean")
    await _seed(session_factory, "c-late", late=True)
    await _seed(session_factory, "c-poison", quality="funding_sim_broken")

    agg = await _interactor(engine_registry).execute(TEST_MODE, now=_NOW)

    assert agg.closed_total == 3
    assert agg.measured == 1  # only the clean, on-time row aggregates
    assert agg.late_excluded == 1
    assert agg.quality_excluded == 1
    assert {r.live_position_id for r in agg.items} == {"c-clean", "c-late", "c-poison"}
    assert agg.realized_gap_usd == Decimal("-3.0")  # unchanged by excluded rows


async def test_state_counts_cover_open_skipped_unquotable(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry: Any,
) -> None:
    await _seed(session_factory, "c-open", closed=False)
    await _seed(session_factory, "c-skip", kind="counterfactual_skipped", closed=False)
    await _seed(session_factory, "c-blind", closed=False, unquotable="hyperliquid")

    agg = await _interactor(engine_registry).execute(TEST_MODE, now=_NOW)

    assert agg.closed_total == 0
    assert agg.open_mirrors == 2  # c-open + c-blind (mirrored, not closed)
    assert agg.counterfactual_skipped == 1
    assert agg.unquotable_total == 1
    assert agg.measured == 0  # and the zeros above it are therefore vacuous


async def test_period_filters_on_live_close_time(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry: Any,
) -> None:
    await _seed(session_factory, "c-recent")
    async with session_factory() as session:
        await session.execute(
            text("UPDATE mirror_comparisons SET live_closed_at = :old WHERE live_position_id = 'c-recent'"),
            {"old": _NOW - timedelta(days=40)},
        )
        await session.commit()

    agg = await _interactor(engine_registry).execute(TEST_MODE, period="30d", now=_NOW)
    assert agg.closed_total == 0
    agg_all = await _interactor(engine_registry).execute(TEST_MODE, period="all", now=_NOW)
    assert agg_all.closed_total == 1


async def test_endpoint_round_trip_and_validation(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _seed(session_factory, "c-wire")

    resp = trading_client.get(f"/api/v1/bots/{TEST_MODE}/comparisons", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["measured"] == 1
    assert body["realized_gap_usd"] == pytest.approx(-3.0)
    (item,) = body["items"]
    assert item["live_position_id"] == "c-wire"
    assert item["delta_notify_close_sec"] == pytest.approx(0.02)

    assert trading_client.get("/api/v1/bots/dry_run/comparisons", headers=auth_headers).status_code == 404
    assert (
        trading_client.get(
            f"/api/v1/bots/{TEST_MODE}/comparisons", headers=auth_headers, params={"period": "1y"}
        ).status_code
        == 422
    )
