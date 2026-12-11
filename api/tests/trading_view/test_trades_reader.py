from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.tests.trading_view.conftest import TEST_MODE, insert_trade
from api.trading_view.infrastructure.trades_reader import TradesReader


pytestmark = pytest.mark.asyncio


_NOW = datetime.now(UTC)


async def _seed_basic(sf: async_sessionmaker[AsyncSession]) -> None:
    base_open = _NOW - timedelta(days=5)
    await insert_trade(
        sf,
        position_id="p1",
        symbol="BTCUSDT",
        long_exchange="hyperliquid",
        short_exchange="binance",
        opened_at=base_open,
        closed_at=base_open + timedelta(hours=12),
        realized_pnl_usd="2.50",
        funding_received_usd="0.30",
        total_fees_usd="0.10",
        close_reason="target_reached",
    )
    await insert_trade(
        sf,
        position_id="p2",
        symbol="ETHUSDT",
        long_exchange="aster",
        short_exchange="okx",
        opened_at=base_open + timedelta(hours=2),
        closed_at=base_open + timedelta(hours=20),
        realized_pnl_usd="-1.00",
        funding_received_usd="0.50",
        total_fees_usd="0.05",
        close_reason="hsl",
    )
    await insert_trade(
        sf,
        position_id="p3",
        symbol="BTCUSDT",
        long_exchange="hyperliquid",
        short_exchange="okx",
        opened_at=base_open + timedelta(hours=4),
        closed_at=base_open + timedelta(hours=30),
        realized_pnl_usd="1.20",
        funding_received_usd="0.20",
        total_fees_usd="0.08",
        close_reason="inversion",
    )


async def test_list_since_returns_recent_trades(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    await _seed_basic(session_factory)
    out = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10))
    assert len(out) == 3


async def test_list_since_filters_old_trades(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    long_ago = _NOW - timedelta(days=60)
    await insert_trade(
        session_factory,
        position_id="ancient",
        symbol="BTCUSDT",
        long_exchange="binance",
        short_exchange="okx",
        opened_at=long_ago,
        closed_at=long_ago + timedelta(hours=1),
    )
    await insert_trade(
        session_factory,
        position_id="recent",
        symbol="ETHUSDT",
        long_exchange="binance",
        short_exchange="okx",
        opened_at=_NOW - timedelta(hours=2),
        closed_at=_NOW - timedelta(hours=1),
    )

    out = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=7))
    ids = {t.position_id for t in out}
    assert ids == {"recent"}


async def test_list_since_orders_newest_first(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    await _seed_basic(session_factory)
    out = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10))
    timestamps = [t.closed_at for t in out]
    assert timestamps == sorted(timestamps, reverse=True)


async def test_list_since_filter_by_symbol(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    await _seed_basic(session_factory)
    out = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10), symbol="BTCUSDT")
    assert {t.symbol for t in out} == {"BTCUSDT"}
    assert len(out) == 2


async def test_list_since_filter_by_close_reason(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    await _seed_basic(session_factory)
    out = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10), close_reason="hsl")
    assert {t.close_reason for t in out} == {"hsl"}


async def test_list_since_filter_by_long_and_short_exchange(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    await _seed_basic(session_factory)
    out = await trades_reader.list_since(
        TEST_MODE,
        _NOW - timedelta(days=10),
        long_exchange="hyperliquid",
        short_exchange="binance",
    )
    assert len(out) == 1
    assert out[0].long_exchange == "hyperliquid"
    assert out[0].short_exchange == "binance"


async def test_list_since_pagination(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    base = _NOW - timedelta(days=5)
    for i in range(15):
        await insert_trade(
            session_factory,
            position_id=f"p{i:02d}",
            symbol="BTC",
            long_exchange="x",
            short_exchange="y",
            opened_at=base + timedelta(hours=i),
            closed_at=base + timedelta(hours=i + 1),
        )

    page1 = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10), limit=5, offset=0)
    page2 = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10), limit=5, offset=5)
    page3 = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10), limit=5, offset=10)

    assert len(page1) == len(page2) == len(page3) == 5
    all_ids = {t.position_id for t in page1 + page2 + page3}
    assert len(all_ids) == 15  # no overlap


async def test_list_since_computes_duration_hours(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    base = _NOW - timedelta(days=2)
    await insert_trade(
        session_factory,
        position_id="dur",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=base,
        closed_at=base + timedelta(hours=18, minutes=30),
    )
    [trade] = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10))
    assert trade.duration_hours == pytest.approx(18.5, abs=0.01)


async def test_count_since_independent_of_limit(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    await _seed_basic(session_factory)
    total = await trades_reader.count_since(TEST_MODE, _NOW - timedelta(days=10))
    page = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10), limit=1)
    assert total == 3
    assert len(page) == 1


async def test_symbol_filter_uses_substring_match(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    """Operator types ``BTC`` and expects all BTC* tickers - exact match was the bug; substring fixes
    it.
    """
    base = _NOW - timedelta(hours=10)
    for sym in ("BTCUSDT", "BTCUSD", "ETHUSDT"):
        await insert_trade(
            session_factory,
            position_id=f"p_{sym}",
            symbol=sym,
            long_exchange="x",
            short_exchange="y",
            opened_at=base,
            closed_at=base + timedelta(hours=1),
        )

    # Substring: "BTC" matches the two BTC tickers, not ETHUSDT.
    out = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=2), symbol="BTC")
    assert {t.symbol for t in out} == {"BTCUSDT", "BTCUSD"}

    # Count uses the same filter
    total = await trades_reader.count_since(TEST_MODE, _NOW - timedelta(days=2), symbol="BTC")
    assert total == 2


async def test_basis_pnl_back_derived_from_persisted_components(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    """basis_pnl_usd = realized - funding + fees (inverse of PositionClosed identity)."""
    base = _NOW - timedelta(hours=10)
    await insert_trade(
        session_factory,
        position_id="b1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
        realized_pnl_usd="2.40",  # = basis(2.20) + funding(0.30) - fees(0.10)
        funding_received_usd="0.30",
        total_fees_usd="0.10",
    )
    [view] = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10))
    assert view.basis_pnl_usd == pytest.approx(2.20)
    # Identity check.
    assert view.realized_pnl_usd == pytest.approx(view.basis_pnl_usd + view.funding_received_usd - view.total_fees_usd)


async def test_realized_pnl_until_sums_closed_trades_only(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    base = _NOW - timedelta(hours=10)
    for i, pnl in enumerate(["1.00", "-0.50", "2.00"]):
        await insert_trade(
            session_factory,
            position_id=f"p{i}",
            symbol="BTC",
            long_exchange="x",
            short_exchange="y",
            opened_at=base,
            closed_at=base + timedelta(hours=i + 1),
            realized_pnl_usd=pnl,
        )
    # Future trade should be excluded.
    await insert_trade(
        session_factory,
        position_id="future",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=_NOW + timedelta(days=1),
        closed_at=_NOW + timedelta(days=2),
        realized_pnl_usd="999.0",
    )
    total = await trades_reader.realized_pnl_until(TEST_MODE, _NOW)
    assert total == pytest.approx(2.50)


async def test_dex_side_resolves_per_trade_from_config(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
    tmp_path,
) -> None:
    import orjson

    from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry

    config = tmp_path / "config.live.json"
    config.write_bytes(orjson.dumps({"trading_dex": ["aster", "hyperliquid"]}))
    reader = TradesReader(engine_registry, DexVenuesRegistry({TEST_MODE: config}))

    base = _NOW - timedelta(hours=4)
    await insert_trade(
        session_factory,
        position_id="long_dex",
        symbol="BTC",
        long_exchange="hyperliquid",
        short_exchange="binance",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
    )
    await insert_trade(
        session_factory,
        position_id="short_dex",
        symbol="ETH",
        long_exchange="binance",
        short_exchange="aster",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
    )
    await insert_trade(
        session_factory,
        position_id="cex_only",
        symbol="SOL",
        long_exchange="binance",
        short_exchange="okx",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
    )

    by_id = {t.position_id: t for t in await reader.list_since(TEST_MODE, _NOW - timedelta(days=30))}
    assert by_id["long_dex"].dex_side == "long"
    assert by_id["short_dex"].dex_side == "short"
    assert by_id["cex_only"].dex_side is None


async def test_dex_side_resolves_via_shared_registry_without_config(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
) -> None:
    """Even when the bot's config map is empty (no trading_dex), the shared DEX_VENUES set tells us
    hyperliquid is a DEX - no per-bot config wiring required.
    """
    from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry

    reader = TradesReader(engine_registry, DexVenuesRegistry({}))
    base = _NOW - timedelta(hours=2)
    await insert_trade(
        session_factory,
        position_id="p",
        symbol="BTC",
        long_exchange="hyperliquid",
        short_exchange="binance",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
    )
    [view] = await reader.list_since(TEST_MODE, _NOW - timedelta(days=1))
    assert view.dex_side == "long"


async def test_dex_side_is_none_for_unknown_venue(
    session_factory: async_sessionmaker[AsyncSession],
    engine_registry,
) -> None:
    """Venue absent from shared DEX_VENUES AND trading_dex -> None."""
    from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry

    reader = TradesReader(engine_registry, DexVenuesRegistry({}))
    base = _NOW - timedelta(hours=2)
    await insert_trade(
        session_factory,
        position_id="p",
        symbol="BTC",
        long_exchange="some_unknown_dex",
        short_exchange="binance",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
    )
    [view] = await reader.list_since(TEST_MODE, _NOW - timedelta(days=1))
    assert view.dex_side is None


async def test_until_bounds_list_and_count_exclusively(
    session_factory: async_sessionmaker[AsyncSession],
    trades_reader: TradesReader,
) -> None:
    await _seed_basic(session_factory)
    base_open = _NOW - timedelta(days=5)
    # p2 closes exactly at the cutoff - exclusive `until` must drop it.
    cutoff = base_open + timedelta(hours=20)

    out = await trades_reader.list_since(TEST_MODE, _NOW - timedelta(days=10), until=cutoff)
    assert [t.position_id for t in out] == ["p1"]

    n = await trades_reader.count_since(TEST_MODE, _NOW - timedelta(days=10), until=cutoff)
    assert n == 1


class TestArtifactTradesAreInvisibleToTheDashboard:
    """The guard-era registry: rows stay in the DB; the dashboard's lists, counts and PnL do not count
    them; other modes are untouched.
    """

    @pytest.fixture(autouse=True)
    def _registry(self, monkeypatch: pytest.MonkeyPatch):
        from api.trading_view.domain import artifact_trades

        monkeypatch.setattr(
            artifact_trades,
            "ARTIFACT_POSITION_IDS",
            {TEST_MODE: frozenset({"pos-artifact"})},
        )

    @pytest.mark.asyncio
    async def test_excluded_from_list_count_and_pnl(self, trades_reader, session_factory) -> None:
        t = _NOW - timedelta(hours=12)
        common = {
            "symbol": "TUTUSDT",
            "long_exchange": "aster",
            "short_exchange": "gate",
            "opened_at": t - timedelta(hours=1),
        }
        await insert_trade(
            session_factory, position_id="pos-artifact", closed_at=t, realized_pnl_usd="-406.94", **common
        )
        await insert_trade(session_factory, position_id="pos-ok", closed_at=t, realized_pnl_usd="5.00", **common)

        trades = await trades_reader.list_since(TEST_MODE, t - timedelta(days=1))
        n = await trades_reader.count_since(TEST_MODE, t - timedelta(days=1))
        pnl = await trades_reader.realized_pnl_until(TEST_MODE, t + timedelta(days=1))

        assert [tr.position_id for tr in trades] == ["pos-ok"]
        assert n == 1
        assert pnl == pytest.approx(5.00)

    def test_the_filter_is_scoped_to_its_mode(self) -> None:
        """dry artifacts must not shadow live trades that happen to share an id - the clause is empty
        for any mode without entries.
        """
        from api.trading_view.domain.artifact_trades import artifact_sql_filter

        assert artifact_sql_filter("some_other_mode") == ""
