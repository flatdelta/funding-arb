"""Failed-entry friction: reader predicate + pairing math + endpoint."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.tests.trading_view.conftest import TEST_MODE, insert_order, insert_position
from api.trading_view.application.interactors.friction_queries import (
    GetFailedEntryFrictionInteractor,
)
from api.trading_view.domain.views import OrphanOrderRow
from api.trading_view.infrastructure.orphan_orders_reader import OrphanOrdersReader


_NOW = datetime.now(UTC)
_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
_SETTLED = _NOW - timedelta(hours=1)


# Reader: the orphan predicate


async def test_reader_returns_only_settled_filled_orphans(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
) -> None:
    # Orphan: filled, phantom position id, settled long ago - counted.
    await insert_order(session_factory, order_id="o-orphan", position_id="ghost-1", leg_role="open_long")
    # Orphan with NULL position_id (abandoned open) - counted.
    await insert_order(session_factory, order_id="o-null", position_id=None, leg_role="open_short")
    # Linked to a real position - not an orphan.
    await insert_position(
        session_factory, id="p-real", symbol="BTCUSDT", state="open", long_exchange="binance", short_exchange="okx"
    )
    await insert_order(session_factory, order_id="o-linked", position_id="p-real", leg_role="open_long")
    # Submitted-but-never-filled rollback - no money moved, not counted.
    await insert_order(
        session_factory, order_id="o-unfilled", position_id="ghost-1", leg_role="rollback_long", state="submitted"
    )
    # Filled seconds ago - in-flight open whose position row is still coming.
    await insert_order(
        session_factory,
        order_id="o-inflight",
        position_id="ghost-2",
        leg_role="open_long",
        filled_at=_NOW,
        updated_at=_NOW,
    )

    reader = OrphanOrdersReader(engine_registry)
    rows = await reader.list_orphans(TEST_MODE, since=_EPOCH, until=_NOW + timedelta(days=1), settled_before=_SETTLED)

    assert {r.order_id for r in rows} == {"o-orphan", "o-null"}
    (null_row,) = [r for r in rows if r.order_id == "o-null"]
    assert null_row.position_id is None


async def test_reader_period_bounds_use_fill_moment(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
) -> None:
    old = _NOW - timedelta(days=40)
    await insert_order(
        session_factory, order_id="o-old", position_id="ghost-old", leg_role="open_long", filled_at=old, updated_at=old
    )
    reader = OrphanOrdersReader(engine_registry)
    assert await reader.list_orphans(TEST_MODE, since=_NOW - timedelta(days=30), until=_NOW, settled_before=_NOW) == []
    rows = await reader.list_orphans(TEST_MODE, since=_NOW - timedelta(days=60), until=_NOW, settled_before=_NOW)
    assert [r.order_id for r in rows] == ["o-old"]


# Interactor: pairing math over a fake port


class _FakeTakerFees:
    """The configured taker rates, as the port hands them over."""

    def __init__(self, rates: dict[str, float] | None = None) -> None:
        self.rates = rates if rates is not None else {"binance": 0.0004, "aster": 0.00045}

    def for_mode(self, mode: str) -> dict[str, float]:
        return self.rates


def _interactor(reader: _FakeReader, rates: dict[str, float] | None = None) -> GetFailedEntryFrictionInteractor:
    return GetFailedEntryFrictionInteractor(reader, _FakeTakerFees(rates))


class _FakeReader:
    def __init__(self, rows: list[OrphanOrderRow]) -> None:
        self.rows = rows
        self.calls: list[dict[str, datetime]] = []

    async def list_orphans(
        self, mode: str, *, since: datetime, until: datetime, settled_before: datetime
    ) -> list[OrphanOrderRow]:
        self.calls.append({"since": since, "until": until, "settled_before": settled_before})
        return self.rows


def _row(
    order_id: str,
    *,
    position_id: str | None = "ghost",
    leg_role: str = "open_long",
    exchange: str = "binance",
    symbol: str = "BTCUSDT",
    fill_price: float | None = 100.0,
    filled_quantity: float | None = 1.0,
    fees: float = 0.1,
    fees_source: str | None = "exchange",
    at: datetime = _NOW - timedelta(hours=3),
) -> OrphanOrderRow:
    return OrphanOrderRow(
        order_id=order_id,
        position_id=position_id,
        leg_role=leg_role,
        exchange=exchange,
        symbol=symbol,
        fill_price=fill_price,
        filled_quantity=filled_quantity,
        fees_paid_usd=fees,
        fees_source=fees_source,
        happened_at=at,
    )


async def test_paired_rollback_prices_the_round_trip() -> None:
    # Bought 1 @ 100, unwound 1 @ 99: price PnL -1.0, fees 0.2, net -1.2.
    reader = _FakeReader(
        [
            _row("o1", leg_role="open_long", fill_price=100.0),
            _row("o2", leg_role="rollback_long", fill_price=99.0),
        ]
    )
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)

    assert (result.orders, result.groups, result.paired_groups, result.unpaired_groups) == (2, 1, 1, 0)
    assert result.paired_price_pnl_usd == pytest.approx(-1.0)
    assert result.fees_usd == pytest.approx(0.2)
    assert result.net_usd == pytest.approx(-1.2)
    (group,) = result.items
    assert group.paired and group.price_pnl_usd == pytest.approx(-1.0)
    assert group.exchanges == ("binance",)
    # Grace propagated: the reader saw settled_before = now - grace.
    assert reader.calls[0]["settled_before"] == _NOW - timedelta(minutes=15)


async def test_short_side_signs_mirror() -> None:
    # Sold 2 @ 100 (open_short, cash +200), bought back 2 @ 99 (-198): +2.0.
    reader = _FakeReader(
        [
            _row("o1", leg_role="open_short", fill_price=100.0, filled_quantity=2.0),
            _row("o2", leg_role="rollback_short", fill_price=99.0, filled_quantity=-2.0),
        ]
    )
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    assert result.paired_price_pnl_usd == pytest.approx(2.0)


async def test_close_roles_also_unwind() -> None:
    # RIF-class: the unwind was recorded as a close, not a rollback.
    reader = _FakeReader(
        [
            _row("o1", leg_role="open_long", fill_price=100.0),
            _row("o2", leg_role="close_long", fill_price=100.5),
        ]
    )
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    assert result.paired_price_pnl_usd == pytest.approx(0.5)


async def test_unpaired_group_price_is_none_not_zero() -> None:
    # Entry paid, no unwind row anywhere: fees measured, price leg not.
    reader = _FakeReader([_row("o1", leg_role="open_long", fees=0.4)])
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)

    assert (result.paired_groups, result.unpaired_groups) == (0, 1)
    (group,) = result.items
    assert group.price_pnl_usd is None and not group.paired
    assert result.paired_price_pnl_usd == 0.0  # vacuous - disambiguated by paired_groups == 0
    assert result.net_usd == pytest.approx(-0.4)  # the measured floor: fees only


async def test_quantity_tolerance_not_exact_boundary() -> None:
    # Venue rounding: unwound 0.99995 of 1.0 - within 1e-4 relative tolerance.
    within = _FakeReader(
        [
            _row("o1", leg_role="open_long", filled_quantity=1.0),
            _row("o2", leg_role="rollback_long", filled_quantity=0.99995, fill_price=100.0),
        ]
    )
    result = await _interactor(within).execute(TEST_MODE, now=_NOW)
    assert result.paired_groups == 1

    # A genuinely half-unwound leg does not reconcile.
    beyond = _FakeReader(
        [
            _row("o1", leg_role="open_long", filled_quantity=1.0),
            _row("o2", leg_role="rollback_long", filled_quantity=0.5, fill_price=100.0),
        ]
    )
    result = await _interactor(beyond).execute(TEST_MODE, now=_NOW)
    assert result.paired_groups == 0


async def test_priceless_fill_taints_the_subleg() -> None:
    reader = _FakeReader(
        [
            _row("o1", leg_role="open_long", fill_price=None),
            _row("o2", leg_role="rollback_long", fill_price=99.0),
        ]
    )
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    (group,) = result.items
    assert group.price_pnl_usd is None


async def test_unknown_role_taints_the_subleg() -> None:
    reader = _FakeReader([_row("o1", leg_role="mystery")])
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    assert result.unpaired_groups == 1


async def test_two_exchange_group_pairs_only_when_both_legs_reconcile() -> None:
    # Both legs filled, finalize failed, both rolled back - fully paired.
    reader = _FakeReader(
        [
            _row("o1", leg_role="open_long", exchange="binance", fill_price=100.0),
            _row("o2", leg_role="rollback_long", exchange="binance", fill_price=99.0),
            _row("o3", leg_role="open_short", exchange="okx", fill_price=100.0),
            _row("o4", leg_role="rollback_short", exchange="okx", fill_price=100.5),
        ]
    )
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    (group,) = result.items
    assert group.paired and group.exchanges == ("binance", "okx")
    assert group.price_pnl_usd == pytest.approx(-1.0 - 0.5)

    # One exchange unwound, the other naked: the group must not price.
    partial = _FakeReader(
        [
            _row("o1", leg_role="open_long", exchange="binance", fill_price=100.0),
            _row("o2", leg_role="rollback_long", exchange="binance", fill_price=99.0),
            _row("o3", leg_role="open_short", exchange="okx", fill_price=100.0),
        ]
    )
    result = await _interactor(partial).execute(TEST_MODE, now=_NOW)
    (group,) = result.items
    assert group.price_pnl_usd is None and not group.paired


async def test_null_position_orders_are_solo_groups() -> None:
    reader = _FakeReader(
        [
            _row("o1", position_id=None, leg_role="open_long"),
            _row("o2", position_id=None, leg_role="rollback_long"),
        ]
    )
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    # Nothing to pair a link-less order against - two solo groups.
    assert result.groups == 2
    assert {g.group_id for g in result.items} == {"order:o1", "order:o2"}


async def test_empty_period_is_all_zeros_with_zero_counts() -> None:
    reader = _FakeReader([])
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    assert (result.orders, result.groups, result.fees_usd, result.net_usd) == (0, 0, 0.0, 0.0)
    assert (result.fees_unmeasured_usd, result.net_bound_usd) == (0.0, 0.0)
    assert (result.unmeasured_fee_fills, result.unbounded_fee_fills) == (0, 0)
    assert result.items == []


async def test_custom_bounds_pass_through_and_wallclock_default() -> None:
    reader = _FakeReader([])
    lo, hi = _NOW - timedelta(days=2), _NOW - timedelta(days=1)
    result = await _interactor(reader).execute(TEST_MODE, since=lo, until=hi)
    assert result.period == "custom"
    assert reader.calls[0]["since"] == lo
    assert reader.calls[0]["until"] == hi


# Interactor: the fee half, measured vs merely absent


async def test_unrecorded_fee_is_estimated_beside_the_recorded_total() -> None:
    # The live shape: aster answered with no fee at all on both legs.
    reader = _FakeReader(
        [
            _row("o1", leg_role="open_long", exchange="aster", fill_price=100.0, fees=0.0, fees_source="unknown"),
            _row("o2", leg_role="rollback_long", exchange="aster", fill_price=99.0, fees=0.0, fees_source="unknown"),
        ]
    )
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)

    assert result.fees_usd == 0.0  # nothing was recorded
    assert result.unmeasured_fee_fills == 2 and result.unbounded_fee_fills == 0
    assert result.fees_unmeasured_usd == pytest.approx((100.0 + 99.0) * 0.00045)
    assert result.net_usd == pytest.approx(-1.0)  # the recorded floor is unchanged
    assert result.net_bound_usd == pytest.approx(-1.0 - (100.0 + 99.0) * 0.00045)
    (group,) = result.items
    assert group.unmeasured_fee_fills == 2
    assert group.fees_unmeasured_usd == pytest.approx((100.0 + 99.0) * 0.00045)


async def test_recorded_zero_fee_is_a_measured_zero() -> None:
    # lighter really does charge nothing, and the row says who said so.
    reader = _FakeReader([_row("o1", exchange="lighter", fees=0.0, fees_source="exchange")])
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    assert (result.fees_usd, result.fees_unmeasured_usd) == (0.0, 0.0)
    assert (result.unmeasured_fee_fills, result.unbounded_fee_fills) == (0, 0)


async def test_bot_supplied_default_fee_counts_as_recorded() -> None:
    # fees_source='default' is the bot booking the configured rate itself: an
    # assumption, but one that is already inside fees_usd.
    reader = _FakeReader([_row("o1", exchange="bingx", fees=0.17, fees_source="default")])
    result = await _interactor(reader, {"bingx": 0.0005}).execute(TEST_MODE, now=_NOW)
    assert result.fees_usd == pytest.approx(0.17)
    assert (result.fees_unmeasured_usd, result.unmeasured_fee_fills) == (0.0, 0)


async def test_amount_on_the_row_outranks_a_missing_source() -> None:
    # Money on the row is money, whatever the provenance column says.
    reader = _FakeReader([_row("o1", fees=0.42, fees_source="unknown")])
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    assert result.fees_usd == pytest.approx(0.42)
    assert result.unmeasured_fee_fills == 0


async def test_venue_without_a_configured_rate_is_unbounded_not_zero() -> None:
    reader = _FakeReader([_row("o1", exchange="kucoin", fees=0.0, fees_source="unknown")])
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    assert result.unmeasured_fee_fills == 1 and result.unbounded_fee_fills == 1
    assert result.fees_unmeasured_usd == 0.0  # the estimate could not be made
    assert result.net_bound_usd == result.net_usd


async def test_priceless_fill_cannot_be_fee_estimated_either() -> None:
    reader = _FakeReader([_row("o1", fill_price=None, fees=0.0, fees_source="unknown")])
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    assert (result.unmeasured_fee_fills, result.unbounded_fee_fills) == (1, 1)
    assert result.fees_unmeasured_usd == 0.0


async def test_null_fee_source_reads_as_unrecorded() -> None:
    # Rows written before migration 0006 carry no source at all.
    reader = _FakeReader([_row("o1", fees=0.0, fees_source=None)])
    result = await _interactor(reader).execute(TEST_MODE, now=_NOW)
    assert result.unmeasured_fee_fills == 1
    assert result.fees_unmeasured_usd == pytest.approx(100.0 * 0.0004)


# Endpoint


async def test_endpoint_round_trip(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    at = _NOW - timedelta(hours=3)
    await insert_order(
        session_factory,
        order_id="e1",
        position_id="ghost-e",
        leg_role="open_long",
        fill_price="100.0",
        filled_quantity="1.0",
        fees_paid_usd="0.25",
        filled_at=at,
        updated_at=at,
    )
    await insert_order(
        session_factory,
        order_id="e2",
        position_id="ghost-e",
        leg_role="rollback_long",
        fill_price="99.5",
        filled_quantity="1.0",
        fees_paid_usd="0.25",
        filled_at=at,
        updated_at=at,
    )

    resp = trading_client.get(f"/api/v1/bots/{TEST_MODE}/trades/failed-entry-friction", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["orders"] == 2
    assert body["paired_groups"] == 1
    assert body["fees_usd"] == pytest.approx(0.5)
    assert body["paired_price_pnl_usd"] == pytest.approx(-0.5)
    assert body["net_usd"] == pytest.approx(-1.0)
    (item,) = body["items"]
    assert item["group_id"] == "ghost-e"
    assert item["paired"] is True


async def test_endpoint_reports_an_unrecorded_fee_as_unmeasured(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The live aster shape, end to end - and the guard on migration 0021."""
    at = _NOW - timedelta(hours=3)
    for order_id, role, price in (("u1", "open_long", "100.0"), ("u2", "rollback_long", "99.0")):
        await insert_order(
            session_factory,
            order_id=order_id,
            position_id="ghost-u",
            leg_role=role,
            exchange="aster",
            fill_price=price,
            filled_quantity="1.0",
            fees_paid_usd="0.0",
            fees_source="unknown",
            filled_at=at,
            updated_at=at,
        )

    resp = trading_client.get(f"/api/v1/bots/{TEST_MODE}/trades/failed-entry-friction", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["fees_usd"] == 0.0
    assert body["unmeasured_fee_fills"] == 2
    assert body["unbounded_fee_fills"] == 2
    assert body["fees_unmeasured_usd"] == 0.0
    assert body["net_bound_usd"] == pytest.approx(body["net_usd"])
    (item,) = body["items"]
    assert item["unmeasured_fee_fills"] == 2


async def test_endpoint_rejects_unknown_mode_and_bad_period(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = trading_client.get("/api/v1/bots/dry_run/trades/failed-entry-friction", headers=auth_headers)
    assert resp.status_code == 404
    resp = trading_client.get(
        f"/api/v1/bots/{TEST_MODE}/trades/failed-entry-friction",
        headers=auth_headers,
        params={"period": "1y"},
    )
    assert resp.status_code == 422
