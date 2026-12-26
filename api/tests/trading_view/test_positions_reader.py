"""PositionsReader unit + schema-drift contract tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.tests.trading_view.conftest import TEST_MODE, insert_order_with_fill, insert_position
from api.trading_view.domain.views import OpenPositionsAggregate
from api.trading_view.infrastructure.positions_reader import PositionsReader
from api.trading_view.presentation.dtos import OpenPositionsResponse


async def test_list_open_returns_only_non_closed_states(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    await insert_position(
        session_factory,
        id="p1",
        symbol="BTCUSDT",
        state="open",
        long_exchange="hyperliquid",
        short_exchange="binance",
    )
    await insert_position(
        session_factory,
        id="p2",
        symbol="ETHUSDT",
        state="pending",
        long_exchange="aster",
        short_exchange="okx",
    )
    await insert_position(
        session_factory,
        id="p3",
        symbol="SOLUSDT",
        state="closed",
        long_exchange="aster",
        short_exchange="okx",
    )
    await insert_position(
        session_factory,
        id="p4",
        symbol="DOGEUSDT",
        state="failed",
        long_exchange="aster",
        short_exchange="okx",
    )
    await insert_position(
        session_factory,
        id="p5",
        symbol="XRPUSDT",
        state="unknown",
        long_exchange="aster",
        short_exchange="okx",
    )

    views = await positions_reader.list_open(TEST_MODE)

    states = {v.state for v in views}
    assert states == {"open", "pending", "unknown"}
    assert {v.id for v in views} == {"p1", "p2", "p5"}


async def test_list_open_orders_newest_first(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    older = datetime.now(UTC) - timedelta(hours=12)
    newer = datetime.now(UTC) - timedelta(hours=1)
    await insert_position(
        session_factory,
        id="old",
        symbol="A",
        state="open",
        long_exchange="x",
        short_exchange="y",
        opened_at=older,
    )
    await insert_position(
        session_factory,
        id="new",
        symbol="B",
        state="open",
        long_exchange="x",
        short_exchange="y",
        opened_at=newer,
    )

    views = await positions_reader.list_open(TEST_MODE)

    assert [v.id for v in views] == ["new", "old"]


async def test_list_open_projects_decimal_strings_to_floats(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    await insert_position(
        session_factory,
        id="dec",
        symbol="BTC",
        state="open",
        long_exchange="hyperliquid",
        short_exchange="binance",
        long_leg_quantity="0.123456",
        long_leg_price="68421.50",
        short_leg_quantity="-0.123456",
        short_leg_price="68420.75",
        funding_received_usd="1.50",
    )

    [view] = await positions_reader.list_open(TEST_MODE)

    assert view.long_leg_quantity == pytest.approx(0.123456)
    assert view.long_leg_price == pytest.approx(68421.50)
    assert view.short_leg_quantity == pytest.approx(-0.123456)
    assert view.funding_received_usd == pytest.approx(1.50)


async def test_list_open_handles_null_reference_prices(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    """Migration 0008 made reference prices optional; legacy rows store NULL."""
    await insert_position(
        session_factory,
        id="legacy",
        symbol="BTC",
        state="open",
        long_exchange="hyperliquid",
        short_exchange="binance",
        long_reference_price=None,
        short_reference_price=None,
    )

    [view] = await positions_reader.list_open(TEST_MODE)

    assert view.long_reference_price is None
    assert view.short_reference_price is None


async def test_get_by_id_returns_position(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    await insert_position(
        session_factory,
        id="want",
        symbol="BTC",
        state="open",
        long_exchange="x",
        short_exchange="y",
    )
    await insert_position(
        session_factory,
        id="other",
        symbol="ETH",
        state="open",
        long_exchange="x",
        short_exchange="y",
    )

    view = await positions_reader.get_by_id(TEST_MODE, "want")

    assert view is not None
    assert view.id == "want"
    assert view.symbol == "BTC"


async def test_get_by_id_returns_none_for_missing(
    positions_reader: PositionsReader,
) -> None:
    assert await positions_reader.get_by_id(TEST_MODE, "nope") is None


async def test_dex_side_resolves_from_configured_venues(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
    tmp_path,
) -> None:
    """``dex_side`` is derived by comparing leg exchanges against the bot's configured ``trading_dex``
    list - the column-level ``dex_side_kind`` is a misleading marker (always ``"dex"`` in real bot
    writes).
    """
    import orjson

    from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry
    from api.trading_view.infrastructure.positions_reader import PositionsReader

    config = tmp_path / "config.live.json"
    config.write_bytes(orjson.dumps({"trading_dex": ["aster", "hyperliquid"]}))
    venues = DexVenuesRegistry({TEST_MODE: config})
    reader = PositionsReader(engine_registry, venues)

    await insert_position(
        session_factory,
        id="long_dex",
        symbol="BTC",
        state="open",
        long_exchange="hyperliquid",
        short_exchange="binance",
    )
    await insert_position(
        session_factory,
        id="short_dex",
        symbol="ETH",
        state="open",
        long_exchange="binance",
        short_exchange="aster",
    )
    await insert_position(
        session_factory,
        id="cex_only",
        symbol="SOL",
        state="open",
        long_exchange="binance",
        short_exchange="okx",
    )

    by_id = {v.id: v for v in await reader.list_open(TEST_MODE)}
    assert by_id["long_dex"].dex_side == "long"
    assert by_id["short_dex"].dex_side == "short"
    assert by_id["cex_only"].dex_side is None


async def test_dex_side_resolves_via_profile_registry_without_config(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    """Even with an empty config map the profile registry still tells us which venues are DEXes -
    hyperliquid (registry: category="dex") wins the 'long' side here without any bot config wiring.
    """
    await insert_position(
        session_factory,
        id="p1",
        symbol="BTC",
        state="open",
        long_exchange="hyperliquid",
        short_exchange="binance",
    )
    [view] = await positions_reader.list_open(TEST_MODE)
    assert view.dex_side == "long"


async def test_dex_side_is_none_for_unknown_venue(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    """A venue that is neither in the profile registry nor in trading_dex config falls back to None -
    we don't guess.
    """
    await insert_position(
        session_factory,
        id="p1",
        symbol="BTC",
        state="open",
        long_exchange="some_unknown_dex",
        short_exchange="binance",
    )
    [view] = await positions_reader.list_open(TEST_MODE)
    assert view.dex_side is None


async def test_basis_bps_derived_from_reference_prices(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    await insert_position(
        session_factory,
        id="b1",
        symbol="BTC",
        state="open",
        long_exchange="x",
        short_exchange="y",
        long_reference_price="100.5",
        short_reference_price="100.0",
    )
    [view] = await positions_reader.list_open(TEST_MODE)
    # (100.5 - 100.0) / 100.25 * 10000 ~ 49.875
    assert view.basis_bps == pytest.approx(49.875, abs=0.01)


async def test_basis_bps_is_none_when_refs_missing(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    await insert_position(
        session_factory,
        id="legacy",
        symbol="BTC",
        state="open",
        long_exchange="x",
        short_exchange="y",
        long_reference_price=None,
        short_reference_price=None,
    )
    [view] = await positions_reader.list_open(TEST_MODE)
    assert view.basis_bps is None


async def test_total_fees_usd_projects_positions_fees_paid_column(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    """The bot writes cumulative fees to ``positions.fees_paid_usd``; we expose the same value as
    ``total_fees_usd`` so the dashboard can render the full ``unrealized = basis + funding - fees``
    identity.
    """
    await insert_position(
        session_factory,
        id="fees1",
        symbol="BTC",
        state="open",
        long_exchange="x",
        short_exchange="y",
        fees_paid_usd="0.42",
    )
    [view] = await positions_reader.list_open(TEST_MODE)
    assert view.total_fees_usd == pytest.approx(0.42)


async def test_total_fees_usd_defaults_to_zero(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    await insert_position(
        session_factory,
        id="zero",
        symbol="BTC",
        state="open",
        long_exchange="x",
        short_exchange="y",
        # fees_paid_usd left at default ("0")
    )
    [view] = await positions_reader.list_open(TEST_MODE)
    assert view.total_fees_usd == 0.0


async def test_basis_pnl_usd_uses_latest_prices(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
    tmp_path,
) -> None:
    """basis_pnl_usd is computed from the daemon's latest mid prices, not from the entry-time reference
    prices stored on the position row.
    """
    from datetime import UTC, datetime

    from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry
    from api.trading_view.infrastructure.latest_prices_reader import LatestPricesReader
    from data_daemon.domain.models import PriceRecord
    from data_daemon.infrastructure.persistence.parquet_writer import (
        ParquetMarketDataWriter,
    )
    from shared.market_data_schema import PRICES_HOURLY_DIRNAME

    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    ts = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    # Long-leg current 102 vs entry 100 -> +2 long; short-leg current 101.5 vs
    # entry 100 -> -1.5 short.
    writer.append_prices(
        [
            PriceRecord(timestamp=ts, symbol="BTC", exchange="binance", price=102.0),
            PriceRecord(timestamp=ts, symbol="BTC", exchange="okx", price=101.5),
        ]
    )

    reader = PositionsReader(
        engine_registry,
        DexVenuesRegistry({}),
        LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME),
    )

    await insert_position(
        session_factory,
        id="bp1",
        symbol="BTC",
        state="open",
        long_exchange="binance",
        short_exchange="okx",
        long_leg_price="100.0",
        short_leg_price="100.0",
        long_leg_quantity="1.0",
        short_leg_quantity="-1.0",
        funding_received_usd="3",
        fees_paid_usd="1",
    )

    [view] = await reader.list_open(TEST_MODE)
    assert view.basis_pnl_usd == pytest.approx(0.5)
    response = OpenPositionsResponse.from_aggregate(OpenPositionsAggregate(items=[view], equity_usd=None))
    assert response.items[0].unrealized_pnl_usd == pytest.approx(2.5)  # with the funding, less the fees
    assert response.open_price_pnl_usd == pytest.approx(0.5)  # the price move alone
    assert response.unpriced == 0
    # Current marks exposed for UI; leg PnLs sum to basis_pnl_usd.
    assert view.long_current_price == pytest.approx(102.0)
    assert view.short_current_price == pytest.approx(101.5)
    assert view.long_leg_pnl_usd == pytest.approx(2.0)
    assert view.short_leg_pnl_usd == pytest.approx(-1.5)
    assert view.long_leg_pnl_usd + view.short_leg_pnl_usd == pytest.approx(view.basis_pnl_usd)


async def test_basis_pnl_usd_is_none_when_prices_missing(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    """The default fixture does not wire a LatestPricesReader; basis_pnl_usd should degrade to ``None``
    rather than the call exploding.
    """
    await insert_position(
        session_factory,
        id="np",
        symbol="BTC",
        state="open",
        long_exchange="binance",
        short_exchange="okx",
    )
    [view] = await positions_reader.list_open(TEST_MODE)
    assert view.basis_pnl_usd is None
    # Companion fields degrade the same way - partial numbers would mislead.
    assert view.long_current_price is None
    assert view.short_current_price is None
    assert view.long_leg_pnl_usd is None
    assert view.short_leg_pnl_usd is None
    # Funding-interval fields likewise default to None when the reader isn't wired.
    assert view.long_funding_interval_hours is None
    assert view.short_funding_interval_hours is None
    assert view.long_next_funding_at is None
    assert view.short_next_funding_at is None


async def test_funding_intervals_and_next_funding_at(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
    tmp_path,
) -> None:
    """Funding intervals come from the daemon's funding_rates parquet; next_funding_at is computed off
    them per leg.
    """
    from datetime import UTC, datetime

    from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry
    from api.trading_view.infrastructure.latest_funding_reader import LatestFundingReader
    from data_daemon.domain.models import FundingRateRecord
    from data_daemon.infrastructure.persistence.parquet_writer import (
        ParquetMarketDataWriter,
    )
    from shared.market_data_schema import FUNDING_RATES_DIRNAME

    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    ts = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    # Long-leg binance funds every 4h, short-leg okx every 8h.
    writer.append_funding_rates(
        [
            FundingRateRecord(
                timestamp=ts,
                symbol="BTC",
                exchange="binance",
                rate=0.0001,
                rate_8h=0.0001,
                interval_hours=4,
            ),
            FundingRateRecord(
                timestamp=ts,
                symbol="BTC",
                exchange="okx",
                rate=0.00005,
                rate_8h=0.00005,
                interval_hours=8,
            ),
        ]
    )

    reader = PositionsReader(
        engine_registry,
        DexVenuesRegistry({}),
        latest_prices=None,
        latest_funding=LatestFundingReader(tmp_path / FUNDING_RATES_DIRNAME),
    )

    await insert_position(
        session_factory,
        id="fi1",
        symbol="BTC",
        state="open",
        long_exchange="binance",
        short_exchange="okx",
    )

    [view] = await reader.list_open(TEST_MODE)
    assert view.long_funding_interval_hours == 4
    assert view.short_funding_interval_hours == 8
    # Boundaries are deterministic UTC ticks - we don't assert the exact
    # wall-clock value (test runs at any time), just that each one is strictly
    # in the future and aligned to its interval.
    now_utc = datetime.now(UTC)
    assert view.long_next_funding_at is not None
    assert view.long_next_funding_at > now_utc
    assert view.long_next_funding_at.hour % 4 == 0
    assert view.long_next_funding_at.minute == 0
    assert view.short_next_funding_at is not None
    assert view.short_next_funding_at > now_utc
    assert view.short_next_funding_at.hour % 8 == 0
    assert view.short_next_funding_at.minute == 0


async def test_list_open_returns_empty_when_no_positions(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    """Empty positions table - list_open returns []."""
    rows = await positions_reader.list_open(TEST_MODE)
    assert rows == []


async def test_maker_capture_pct_null_when_no_fills(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    """Legacy position rows have no order_fills - both capture pcts must be None (distinguishable from
    0.0 = "all taker").
    """
    await insert_position(
        session_factory,
        id="no-fills",
        symbol="BTC",
        state="open",
        long_exchange="binance",
        short_exchange="okx",
    )
    [view] = await positions_reader.list_open(TEST_MODE)
    assert view.long_maker_capture_pct is None
    assert view.short_maker_capture_pct is None


async def test_maker_capture_pct_mixed_per_leg(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    """Position with one all-maker long fill + one mixed short fill."""
    await insert_position(
        session_factory,
        id="mixed",
        symbol="BTC",
        state="open",
        long_exchange="binance",
        short_exchange="aster",
    )
    await insert_order_with_fill(
        session_factory,
        order_id="o-long-1",
        position_id="mixed",
        leg_role="open_long",
        side="long",
        is_maker=True,
        qty="1.0",
    )
    await insert_order_with_fill(
        session_factory,
        order_id="o-short-1",
        position_id="mixed",
        leg_role="open_short",
        exchange="aster",
        side="short",
        is_maker=True,
        qty="0.6",
        fill_id="fill-short-maker",
    )
    await insert_order_with_fill(
        session_factory,
        order_id="o-short-2",
        position_id="mixed",
        leg_role="open_short",
        exchange="aster",
        side="short",
        order_type="market",
        is_maker=False,
        qty="0.4",
        fill_id="fill-short-taker",
    )

    [view] = await positions_reader.list_open(TEST_MODE)
    assert view.long_maker_capture_pct == pytest.approx(1.0)
    assert view.short_maker_capture_pct == pytest.approx(0.6)


async def test_maker_capture_close_orders_ignored(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    await insert_position(
        session_factory,
        id="closeonly",
        symbol="BTC",
        state="open",
        long_exchange="binance",
        short_exchange="okx",
    )
    # Only a close fill recorded; opens have no fills.
    await insert_order_with_fill(
        session_factory,
        order_id="o-close-long",
        position_id="closeonly",
        leg_role="close_long",
        side="short",  # close=opposite side
        is_maker=False,
        qty="1.0",
    )

    [view] = await positions_reader.list_open(TEST_MODE)
    assert view.long_maker_capture_pct is None
    assert view.short_maker_capture_pct is None


async def test_get_by_id_returns_capture_metrics(
    session_factory: async_sessionmaker[AsyncSession],
    positions_reader: PositionsReader,
) -> None:
    """The single-position endpoint must also surface capture metrics."""
    await insert_position(
        session_factory,
        id="byid-maker",
        symbol="BTC",
        state="open",
        long_exchange="binance",
        short_exchange="okx",
    )
    await insert_order_with_fill(
        session_factory,
        order_id="o-long-byid",
        position_id="byid-maker",
        leg_role="open_long",
        side="long",
        is_maker=True,
        qty="1.0",
    )

    view = await positions_reader.get_by_id(TEST_MODE, "byid-maker")
    assert view is not None
    assert view.long_maker_capture_pct == pytest.approx(1.0)
    assert view.short_maker_capture_pct is None


def test_no_imports_from_bot_infrastructure() -> None:
    """Layering boundary: production code in api/trading_view/ never imports bot.infrastructure.*"""
    import pathlib

    api_root = pathlib.Path(__file__).resolve().parents[2]
    root = api_root / "trading_view"
    assert root.is_dir(), f"expected {root} to exist"
    offenders: list[str] = []
    for py in root.rglob("*.py"):
        text = py.read_text(encoding="utf-8")
        if "from bot.infrastructure" in text or "import bot.infrastructure" in text:
            offenders.append(str(py))
    assert offenders == [], f"trading_view leaks into bot.infrastructure: {offenders}"


async def test_one_priced_leg_yields_no_position_total(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
    tmp_path,
) -> None:
    """Half a position is not a position."""
    from datetime import UTC, datetime

    from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry
    from api.trading_view.infrastructure.latest_prices_reader import LatestPricesReader
    from data_daemon.domain.models import PriceRecord
    from data_daemon.infrastructure.persistence.parquet_writer import (
        ParquetMarketDataWriter,
    )
    from shared.market_data_schema import PRICES_HOURLY_DIRNAME

    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    ts = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    # Only the aster leg is quoted; phemex went dark under the position.
    writer.append_prices([PriceRecord(timestamp=ts, symbol="ZBT", exchange="aster", price=0.0867)])

    reader = PositionsReader(
        engine_registry,
        DexVenuesRegistry({}),
        LatestPricesReader(tmp_path / PRICES_HOURLY_DIRNAME),
    )

    await insert_position(
        session_factory,
        id="dark1",
        symbol="ZBT",
        state="open",
        long_exchange="aster",
        short_exchange="phemex",
        long_leg_price="0.10475",
        short_leg_price="0.1047",
        long_leg_quantity="2792.0",
        short_leg_quantity="-2792.0",
    )

    [view] = await reader.list_open(TEST_MODE)

    assert view.basis_pnl_usd is None
    assert view.long_leg_pnl_usd == pytest.approx(-50.4, abs=0.1)
    assert view.short_leg_pnl_usd is None
    assert view.short_current_price is None

    # The book's total leaves the position out and says that it did.
    response = OpenPositionsResponse.from_aggregate(OpenPositionsAggregate(items=[view], equity_usd=None))
    assert response.items[0].unrealized_pnl_usd is None
    assert (response.open_price_pnl_usd, response.unpriced) == (0, 1)
