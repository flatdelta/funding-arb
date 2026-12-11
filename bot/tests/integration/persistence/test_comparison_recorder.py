"""comparison-record against the real schema: self-contained rows."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest_asyncio
from sqlalchemy import text

from bot.application.ports.comparison_recorder import (
    LiveSnapshot,
    MirrorCloseFacts,
    MirrorOpenFacts,
)
from bot.infrastructure.shadow.comparison_recorder import SqlComparisonRecorder


@pytest_asyncio.fixture(autouse=True)
async def _clean_comparisons(session_factory) -> None:
    """mirror_comparisons is DDL from a raw-SQL migration - it is not in Base.metadata, so the
    harness's mapped-tables truncation never sees it.
    """
    async with session_factory() as session:
        await session.execute(text("DELETE FROM mirror_comparisons"))
        await session.commit()


_OPENED = datetime(2026, 8, 11, 10, 0, tzinfo=UTC)
_CREATED = _OPENED + timedelta(seconds=4)
_CLOSED = _OPENED + timedelta(hours=6)


def _snapshot(
    *,
    state: str = "open",
    closed: bool = False,
    pid: str = "cmp-1",
    funding: str = "1.0",
) -> LiveSnapshot:
    return LiveSnapshot(
        position_id=pid,
        symbol="ACEUSDT",
        long_exchange="aster",
        short_exchange="binance",
        state=state,
        opened_at=_OPENED,
        created_at=_CREATED,
        closed_at=_CLOSED if closed else None,
        long_leg_quantity=Decimal(2),
        long_leg_price=Decimal(101),
        short_leg_quantity=Decimal(-2),
        short_leg_price=Decimal(99),
        long_exit_price=Decimal(99) if closed else None,
        short_exit_price=Decimal(101) if closed else None,
        close_reason="basis_diverged" if closed else None,
        funding_received_usd=Decimal(funding),
        fees_paid_usd=Decimal("0.3"),
    )


def _open_facts(*, late: bool = False) -> MirrorOpenFacts:
    return MirrorOpenFacts(
        opened_at=_CREATED + timedelta(milliseconds=50),
        sim_long_entry=Decimal(100),
        sim_short_entry=Decimal(100),
        late=late,
        delta_notify_sec=Decimal("0.031"),
    )


def _close_facts(*, late: bool = False) -> MirrorCloseFacts:
    return MirrorCloseFacts(
        closed_at=_CLOSED + timedelta(milliseconds=40),
        sim_long_exit=Decimal(100),
        sim_short_exit=Decimal(100),
        sim_funding_usd=Decimal("5.5"),
        sim_fees_usd=Decimal("0.5"),
        sim_realized_usd=Decimal("5.0"),
        late=late,
    )


async def _row(session_factory, position_id: str = "cmp-1") -> dict:
    async with session_factory() as session:
        return dict(
            (
                await session.execute(
                    text("SELECT * FROM mirror_comparisons WHERE live_position_id = :id"), {"id": position_id}
                )
            )
            .mappings()
            .one()
        )


async def test_record_is_self_contained(session_factory) -> None:
    """The full open+close story reads back and interprets with zero access to funding_bot_live - both
    sides of every axis are in the row.
    """
    rec = SqlComparisonRecorder(session_factory)
    await rec.record_open(_snapshot(funding="1.0"), _open_facts())
    await rec.record_close(_snapshot(state="closed", closed=True, funding="4.0"), _close_facts())

    row = await _row(session_factory)
    # Fill deltas per leg, price-of-reality sign (live worse = positive).
    assert row["delta_fill_open_long_usd"] == Decimal(2)  # (101-100)*2
    assert row["delta_fill_open_short_usd"] == Decimal(2)  # (100-99)*2
    assert row["delta_fill_close_long_usd"] == Decimal(2)  # (100-99)*2
    assert row["delta_fill_close_short_usd"] == Decimal(2)  # (101-100)*2
    # WINDOW-FAIR funding delta: sim 5.5 vs live's in-window NET (4.0 at close
    # minus the 1.0 copied at open) = 5.5 - 3.0.
    assert row["live_funding_at_open"] == Decimal("1.0")
    assert row["delta_funding_usd"] == Decimal("2.5")
    assert row["delta_fees_usd"] == Decimal("0.2")
    # Both realized sides present: live's from copied numbers via the
    # PositionClosed identity, sim's from the mirror.
    assert row["live_realized_usd"] == Decimal("-4.3")  # basis -8 + funding 4 - fees 0.3
    assert row["sim_realized_usd"] == Decimal("5.0")
    assert row["live_close_reason"] == "basis_diverged"


async def test_latency_fields_are_separate_axes(session_factory) -> None:
    rec = SqlComparisonRecorder(session_factory)
    await rec.record_open(_snapshot(), _open_facts())
    row = await _row(session_factory)
    assert row["delta_confirm_sec"] == Decimal(4)  # created_at - opened_at
    assert row["delta_notify_sec"] == Decimal("0.031")
    assert row["delta_fill_open_long_usd"] == Decimal(2)


async def test_late_mirrors_excluded_from_slippage_axes(session_factory) -> None:
    """late=true -> fill deltas NULL (not zero!); funding/fees still count."""
    rec = SqlComparisonRecorder(session_factory)
    await rec.record_open(_snapshot(funding="1.0"), _open_facts(late=True))
    await rec.record_close(_snapshot(state="closed", closed=True, funding="4.0"), _close_facts(late=True))

    row = await _row(session_factory)
    assert row["late"] is True
    assert row["delta_fill_open_long_usd"] is None
    assert row["delta_fill_close_short_usd"] is None
    # The whole point of the open-time copy: a late mirror's funding delta
    # compares only the overlap window, not live's full hold.
    assert row["delta_funding_usd"] == Decimal("2.5")
    assert row["delta_fees_usd"] == Decimal("0.2")


async def test_unquotable_recorded_as_fact(session_factory) -> None:
    rec = SqlComparisonRecorder(session_factory)
    await rec.record_unquotable(_snapshot(), venue="hyperliquid")
    row = await _row(session_factory)
    assert row["kind"] == "mirrored"
    assert row["unquotable_venue"] == "hyperliquid"
    assert row["delta_fill_open_long_usd"] is None


async def test_counterfactual_skipped_row_shape(session_factory) -> None:
    """A failed live entry: symbol, venues, moment - no mirror numbers."""
    rec = SqlComparisonRecorder(session_factory)
    await rec.record_skipped(_snapshot(state="failed"))
    row = await _row(session_factory)
    assert row["kind"] == "counterfactual_skipped"
    assert (row["symbol"], row["long_exchange"], row["short_exchange"]) == ("ACEUSDT", "aster", "binance")
    assert row["live_opened_at"] is not None
    assert row["sim_long_entry"] is None


async def test_duplicate_events_upsert_their_own_half(session_factory) -> None:
    rec = SqlComparisonRecorder(session_factory)
    await rec.record_open(_snapshot(), _open_facts())
    await rec.record_open(_snapshot(), _open_facts())  # duplicate doorbell
    async with session_factory() as session:
        n = (await session.execute(text("SELECT count(*) FROM mirror_comparisons"))).scalar_one()
    assert n == 1


async def test_live_view_columns_semantics_pinned(session_factory) -> None:
    """Contract test on v_shadow_live_positions: the columns the snapshot copier reads exist, and the
    delta_confirm pair is ordered.
    """
    async with session_factory() as session:
        cols = {
            r["column_name"]
            for r in (
                await session.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'v_shadow_live_positions'"
                    )
                )
            ).mappings()
        }
    required = {
        "id", "symbol", "long_exchange", "short_exchange", "state",
        "opened_at", "closed_at", "created_at",
        "long_leg_quantity", "long_leg_price", "short_leg_quantity", "short_leg_price",
        "long_exit_price", "short_exit_price", "close_reason",
        "funding_received_usd", "fees_paid_usd",
    }  # fmt: skip
    assert required <= cols, f"view lost columns: {sorted(required - cols)}"


async def test_defective_live_row_records_absence_not_zeros(session_factory) -> None:
    """A live row missing created_at or exit prices (legacy/manual oddities) must record NULLs - never
    fabricated zeros - while the rest of the row still lands.
    """
    rec = SqlComparisonRecorder(session_factory)
    defective_open = replace(_snapshot(pid="cmp-defect", funding="1.0"), created_at=None)
    await rec.record_open(defective_open, _open_facts())

    defective_close = replace(
        _snapshot(pid="cmp-defect", state="closed", closed=True, funding="4.0"),
        long_exit_price=None,
        short_exit_price=None,
    )
    await rec.record_close(defective_close, _close_facts())

    row = await _row(session_factory, "cmp-defect")
    assert row["delta_confirm_sec"] is None
    assert row["live_realized_usd"] is None
    assert row["delta_fill_close_long_usd"] is None
    # funding still measured, window-fair against the open-time copy
    assert row["delta_funding_usd"] == Decimal("5.5") - (Decimal("4.0") - Decimal("1.0"))
