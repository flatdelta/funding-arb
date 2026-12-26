"""HTTP-level tests for trading_view endpoints."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api.api_platform.infrastructure.sqlalchemy_session import (
    build_read_only_engine,
    build_session_factory,
)
from api.tests.trading_view.conftest import TEST_MODE, insert_position, insert_trade
from api.trading_view.domain.views import _notional


# Auth


@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/v1/bots/live/positions/open",
        "/api/v1/bots/live/positions/some-id",
        "/api/v1/bots/live/trades",
        "/api/v1/bots/live/pnl/summary?period=30d",
    ],
)
def test_endpoint_requires_auth(trading_client: TestClient, endpoint: str) -> None:
    resp = trading_client.get(endpoint)
    assert resp.status_code == 401


# /bots


def test_bots_index_lists_configured_modes(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    """Fixture wires only LIVE - index must reflect that."""
    resp = trading_client.get("/api/v1/bots", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json() == {"modes": ["live"]}


def test_unconfigured_mode_returns_404(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = trading_client.get("/api/v1/bots/dry_run/positions/open", headers=auth_headers)
    assert resp.status_code == 404
    assert resp.json()["code"] == "mode_not_configured"


def test_invalid_mode_string_returns_404(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    """A non-enum-value mode is semantically the same as 'not configured'."""
    resp = trading_client.get("/api/v1/bots/prod/positions/open", headers=auth_headers)
    assert resp.status_code == 404
    assert resp.json()["code"] == "mode_not_configured"


# /positions/open


@pytest.mark.asyncio
async def test_positions_open_returns_seeded_positions(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    """Seed via the same DB URL the API reads from, then hit the endpoint."""
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine: AsyncEngine = build_read_only_engine(db_url)
    sf: async_sessionmaker[AsyncSession] = build_session_factory(engine)

    await insert_position(
        sf,
        id="p1",
        symbol="BTCUSDT",
        state="open",
        long_exchange="hyperliquid",
        short_exchange="binance",
    )
    await insert_position(
        sf,
        id="p2",
        symbol="ETHUSDT",
        state="closed",
        long_exchange="aster",
        short_exchange="okx",
    )
    await engine.dispose()

    resp = trading_client.get("/api/v1/bots/live/positions/open", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == "p1"
    assert body["items"][0]["symbol"] == "BTCUSDT"
    assert (body["items"][0]["long_leg_notional_usd"], body["items"][0]["short_leg_notional_usd"]) == (100.0, 100.0)


def test_a_leg_without_a_fill_has_no_size() -> None:
    assert _notional(None, 100.0) is None
    assert _notional(-2.0, 100.0) == 200.0


@pytest.mark.asyncio
async def test_positions_get_by_id_returns_404_when_missing(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = trading_client.get("/api/v1/bots/live/positions/never-existed", headers=auth_headers)
    assert resp.status_code == 404
    assert resp.json()["code"] == "not_found"


@pytest.mark.asyncio
async def test_positions_get_by_id_returns_view(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine = build_read_only_engine(db_url)
    sf = build_session_factory(engine)
    await insert_position(
        sf,
        id="findme",
        symbol="BTC",
        state="open",
        long_exchange="x",
        short_exchange="y",
    )
    await engine.dispose()

    resp = trading_client.get("/api/v1/bots/live/positions/findme", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["id"] == "findme"


# /trades


@pytest.mark.asyncio
async def test_trades_default_lookback_30d(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine = build_read_only_engine(db_url)
    sf = build_session_factory(engine)
    now = datetime.now(UTC)
    # Inside lookback (5 days ago)
    await insert_trade(
        sf,
        position_id="recent",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=now - timedelta(days=5),
        closed_at=now - timedelta(days=5, hours=-1),
    )
    # Outside default 30d lookback
    await insert_trade(
        sf,
        position_id="ancient",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=now - timedelta(days=60),
        closed_at=now - timedelta(days=60, hours=-1),
    )
    await engine.dispose()

    resp = trading_client.get("/api/v1/bots/live/trades", headers=auth_headers)
    body = resp.json()
    assert resp.status_code == 200
    assert {item["position_id"] for item in body["items"]} == {"recent"}


@pytest.mark.asyncio
async def test_trades_pagination_envelope(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine = build_read_only_engine(db_url)
    sf = build_session_factory(engine)
    base = datetime.now(UTC) - timedelta(days=5)
    for i in range(7):
        await insert_trade(
            sf,
            position_id=f"p{i}",
            symbol="BTC",
            long_exchange="x",
            short_exchange="y",
            opened_at=base + timedelta(hours=i),
            closed_at=base + timedelta(hours=i + 1),
        )
    await engine.dispose()

    resp = trading_client.get("/api/v1/bots/live/trades?limit=3&offset=0", headers=auth_headers)
    body = resp.json()
    assert resp.status_code == 200
    assert set(body.keys()) == {"items", "total", "limit", "offset", "equity_usd"}
    assert body["total"] == 7
    assert body["limit"] == 3
    assert len(body["items"]) == 3


@pytest.mark.asyncio
async def test_trades_filter_by_symbol(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine = build_read_only_engine(db_url)
    sf = build_session_factory(engine)
    base = datetime.now(UTC) - timedelta(days=5)
    await insert_trade(
        sf,
        position_id="b1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
    )
    await insert_trade(
        sf,
        position_id="e1",
        symbol="ETH",
        long_exchange="x",
        short_exchange="y",
        opened_at=base + timedelta(hours=2),
        closed_at=base + timedelta(hours=3),
    )
    await engine.dispose()

    resp = trading_client.get("/api/v1/bots/live/trades?symbol=ETH", headers=auth_headers)
    assert {it["symbol"] for it in resp.json()["items"]} == {"ETH"}


def test_trades_invalid_limit_returns_422(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = trading_client.get("/api/v1/bots/live/trades?limit=10000", headers=auth_headers)
    assert resp.status_code == 422


# /pnl/summary


@pytest.mark.asyncio
async def test_pnl_summary_smoke(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine = build_read_only_engine(db_url)
    sf = build_session_factory(engine)
    base = datetime.now(UTC) - timedelta(hours=5)
    await insert_trade(
        sf,
        position_id="t1",
        symbol="BTC",
        long_exchange="hyperliquid",
        short_exchange="binance",
        opened_at=base,
        closed_at=base + timedelta(hours=1),
        realized_pnl_usd="2.50",
    )
    await engine.dispose()

    resp = trading_client.get("/api/v1/bots/live/pnl/summary?period=7d", headers=auth_headers)
    body = resp.json()
    assert resp.status_code == 200
    assert body["period"] == "7d"
    assert body["trade_count"] == 1
    assert body["realized_pnl_usd"] == pytest.approx(2.50)


def test_pnl_summary_invalid_period_returns_422(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = trading_client.get("/api/v1/bots/live/pnl/summary?period=quarterly", headers=auth_headers)
    assert resp.status_code == 422


# /pnl/daily


@pytest.mark.asyncio
async def test_pnl_daily_returns_gap_filled_buckets(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine = build_read_only_engine(db_url)
    sf = build_session_factory(engine)
    closed = datetime.now(UTC) - timedelta(days=1)
    await insert_trade(
        sf,
        position_id="t1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=closed - timedelta(hours=1),
        closed_at=closed,
        realized_pnl_usd="1.50",
    )
    await engine.dispose()

    resp = trading_client.get("/api/v1/bots/live/pnl/daily?period=7d", headers=auth_headers)
    body = resp.json()
    assert resp.status_code == 200
    assert body["period"] == "7d"
    # 7d window from anchor - at least 8 day buckets (including today).
    assert len(body["items"]) >= 8
    # Items are date-strings; gap-filled days have trade_count=0.
    counts = [it["trade_count"] for it in body["items"]]
    assert sum(counts) == 1
    # Each item carries the basis_pnl_usd field (additive contract).
    assert all("basis_pnl_usd" in it for it in body["items"])


def test_pnl_daily_invalid_period_returns_422(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = trading_client.get("/api/v1/bots/live/pnl/daily?period=quarterly", headers=auth_headers)
    assert resp.status_code == 422


# trades substring filter


@pytest.mark.asyncio
async def test_trades_symbol_substring_match(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    """`?symbol=BTC` should match BTCUSDT, BTCUSD, etc., not exact-only."""
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine = build_read_only_engine(db_url)
    sf = build_session_factory(engine)
    base = datetime.now(UTC) - timedelta(days=2)
    for sym in ("BTCUSDT", "BTCUSD", "ETHUSDT"):
        await insert_trade(
            sf,
            position_id=f"p_{sym}",
            symbol=sym,
            long_exchange="x",
            short_exchange="y",
            opened_at=base,
            closed_at=base + timedelta(hours=1),
        )
    await engine.dispose()

    resp = trading_client.get("/api/v1/bots/live/trades?symbol=BTC", headers=auth_headers)
    body = resp.json()
    assert resp.status_code == 200
    syms = {it["symbol"] for it in body["items"]}
    assert syms == {"BTCUSDT", "BTCUSD"}
    assert body["total"] == 2


# custom date ranges (dashboard r3)


@pytest.mark.asyncio
async def test_trades_until_is_exclusive_upper_bound(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine = build_read_only_engine(db_url)
    sf = build_session_factory(engine)
    now = datetime.now(UTC)
    boundary = now - timedelta(days=3)
    await insert_trade(
        sf,
        position_id="kept",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=now - timedelta(days=5),
        closed_at=now - timedelta(days=4),
    )
    # Closes exactly at the boundary - must be excluded.
    await insert_trade(
        sf,
        position_id="at-boundary",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=now - timedelta(days=4),
        closed_at=boundary,
    )
    await engine.dispose()

    # `+00:00` in a query string decodes to a space - send the Z form, like JS
    # toISOString() does.
    until_q = boundary.isoformat().replace("+00:00", "Z")
    resp = trading_client.get(
        f"/api/v1/bots/live/trades?until={until_q}",
        headers=auth_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert {item["position_id"] for item in body["items"]} == {"kept"}
    assert body["total"] == 1


def test_trades_until_older_than_default_lookback_is_422(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    until = (datetime.now(UTC) - timedelta(days=60)).isoformat().replace("+00:00", "Z")
    resp = trading_client.get(f"/api/v1/bots/live/trades?until={until}", headers=auth_headers)
    assert resp.status_code == 422
    assert "since" in resp.json()["error"]


@pytest.mark.asyncio
async def test_pnl_summary_custom_range(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine = build_read_only_engine(db_url)
    sf = build_session_factory(engine)
    inside = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    outside = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    for pid, closed in (("in-range", inside), ("out-of-range", outside)):
        await insert_trade(
            sf,
            position_id=pid,
            symbol="BTC",
            long_exchange="x",
            short_exchange="y",
            opened_at=closed - timedelta(hours=1),
            closed_at=closed,
            realized_pnl_usd="5.00",
        )
    await engine.dispose()

    resp = trading_client.get(
        "/api/v1/bots/live/pnl/summary?since=2026-06-01T00:00:00Z&until=2026-06-08T00:00:00Z",
        headers=auth_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["period"] == "custom"
    assert body["since"].startswith("2026-06-01")
    assert body["until"].startswith("2026-06-08")
    assert body["trade_count"] == 1
    assert body["by_symbol"] == {"BTC": 5.0}


@pytest.mark.asyncio
async def test_pnl_daily_custom_range(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    settings_for_trading: object,
) -> None:
    db_url = settings_for_trading.bot_modes[TEST_MODE].state_db_url
    engine = build_read_only_engine(db_url)
    sf = build_session_factory(engine)
    closed = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    await insert_trade(
        sf,
        position_id="d1",
        symbol="BTC",
        long_exchange="x",
        short_exchange="y",
        opened_at=closed - timedelta(hours=1),
        closed_at=closed,
        realized_pnl_usd="5.00",
    )
    await engine.dispose()

    resp = trading_client.get(
        "/api/v1/bots/live/pnl/daily?since=2026-06-01T00:00:00Z&until=2026-06-04T00:00:00Z",
        headers=auth_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["period"] == "custom"
    assert [i["date"] for i in body["items"]] == ["2026-06-01", "2026-06-02", "2026-06-03"]
    assert sum(i["trade_count"] for i in body["items"]) == 1


@pytest.mark.parametrize("path", ["pnl/summary", "pnl/daily"])
@pytest.mark.parametrize(
    ("query", "fragment"),
    [
        ("period=30d&since=2026-06-01T00:00:00Z&until=2026-06-08T00:00:00Z", "not both"),
        ("since=2026-06-01T00:00:00Z", "both since and until"),
        ("until=2026-06-08T00:00:00Z", "both since and until"),
        ("since=2026-06-08T00:00:00Z&until=2026-06-01T00:00:00Z", "strictly before"),
    ],
)
def test_pnl_custom_range_validation_422(
    trading_client: TestClient,
    auth_headers: dict[str, str],
    path: str,
    query: str,
    fragment: str,
) -> None:
    resp = trading_client.get(f"/api/v1/bots/live/{path}?{query}", headers=auth_headers)
    assert resp.status_code == 422
    assert fragment in resp.json()["error"]


def test_pnl_daily_custom_range_too_wide_is_422(
    trading_client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    resp = trading_client.get(
        "/api/v1/bots/live/pnl/daily?since=2020-01-01T00:00:00Z&until=2026-01-01T00:00:00Z",
        headers=auth_headers,
    )
    assert resp.status_code == 422
    assert "too wide" in resp.json()["error"]
