"""Fixtures for trading_view tests - schema via alembic (repo-root conftest) + raw inserts."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson
import pytest
import pytest_asyncio
from dishka import AsyncContainer
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api.api_platform.application.settings import ApiSettings
from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.api_platform.infrastructure.sqlalchemy_session import (
    build_read_only_engine,
    build_session_factory,
)
from api.api_platform.presentation.app import create_app
from api.system_view.application.di import SystemViewProvider
from api.system_view.presentation.router import system_bot_router, system_global_router
from api.tests.conftest import TEST_TOKEN
from api.trading_view.application.di import TradingViewProvider
from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry
from api.trading_view.infrastructure.equity_reader import InitialCapitalReader
from api.trading_view.infrastructure.positions_reader import PositionsReader
from api.trading_view.infrastructure.trades_reader import TradesReader
from api.trading_view.presentation.router import trading_router

# Schema is applied via alembic in the repo-root postgres_url fixture, so the
# layout the API SELECTs against is exactly what production migrations produce.
from bot.infrastructure.persistence.models import Base


# Tests that don't care about the multi-mode story stay simple by always using
# "live".
TEST_MODE = "live"


@pytest.fixture
def db_url(postgres_url: str) -> str:
    """Return the session-scoped Postgres testcontainer URL."""
    return postgres_url


@pytest_asyncio.fixture(scope="session")
async def _session_engine(postgres_url: str) -> AsyncEngine:
    # Schema is set up by the repo-root postgres_url fixture via alembic.
    engine = build_read_only_engine(postgres_url)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _truncate_before_test(_session_engine: AsyncEngine) -> None:
    """Reset every mapped table before each test."""
    table_names = ", ".join(t.name for t in reversed(Base.metadata.sorted_tables))
    async with _session_engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE TABLE {table_names} RESTART IDENTITY CASCADE"))


@pytest_asyncio.fixture
async def db_engine(_session_engine: AsyncEngine) -> AsyncEngine:
    """Yield the session-scoped engine."""
    yield _session_engine


@pytest.fixture
def session_factory(db_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return build_session_factory(db_engine)


@pytest.fixture
def engine_registry(db_url: str, db_engine: AsyncEngine) -> BotEngineRegistry:
    """Single-mode (LIVE) registry around the test DB URL."""
    _ = db_engine  # ensure schema is created before any reader query
    return BotEngineRegistry({TEST_MODE: db_url})


@pytest.fixture
def dex_venues_registry(tmp_path: Path) -> DexVenuesRegistry:
    """Empty config map - fixtures that need real DEX venues override."""
    return DexVenuesRegistry({})


@pytest.fixture
def initial_capital_reader(tmp_path: Path) -> InitialCapitalReader:
    """Empty config map - equity returns None unless a test points at a real config."""
    return InitialCapitalReader({})


@pytest.fixture
def positions_reader(
    engine_registry: BotEngineRegistry,
    dex_venues_registry: DexVenuesRegistry,
) -> PositionsReader:
    return PositionsReader(engine_registry, dex_venues_registry)


@pytest.fixture
def trades_reader(engine_registry: BotEngineRegistry) -> TradesReader:
    return TradesReader(engine_registry)


# Seed helpers (raw INSERT against the migrated schema)


_NOW = datetime.now(UTC)


async def insert_position(
    sf: async_sessionmaker[AsyncSession],
    *,
    id: str,
    symbol: str,
    state: str,
    long_exchange: str,
    short_exchange: str,
    dex_side_kind: str = "long",
    opened_at: datetime | None = _NOW - timedelta(hours=4),
    long_leg_quantity: str = "1.0",
    long_leg_price: str = "100.0",
    short_leg_quantity: str = "-1.0",
    short_leg_price: str = "100.0",
    long_reference_price: str | None = "100.0",
    short_reference_price: str | None = "100.0",
    funding_received_usd: str = "0",
    fees_paid_usd: str = "0",
) -> None:
    async with sf() as session:
        await session.execute(
            text(
                """
                INSERT INTO positions (
                    id, symbol, long_exchange, short_exchange, dex_side_kind, state,
                    opened_at, closed_at,
                    long_leg_exchange, long_leg_quantity, long_leg_price,
                    short_leg_exchange, short_leg_quantity, short_leg_price,
                    long_leg_reference_price, short_leg_reference_price,
                    long_exit_price, short_exit_price,
                    close_reason, entry_slippage_fraction,
                    funding_received_usd, fees_paid_usd, last_basis_divergence_fraction,
                    created_at, updated_at
                ) VALUES (
                    :id, :symbol, :long_exchange, :short_exchange, :dex_side_kind, :state,
                    :opened_at, NULL,
                    :long_exchange, :long_leg_quantity, :long_leg_price,
                    :short_exchange, :short_leg_quantity, :short_leg_price,
                    :long_reference_price, :short_reference_price,
                    NULL, NULL,
                    NULL, NULL,
                    :funding_received_usd, :fees_paid_usd, NULL,
                    :now, :now
                )
                """
            ),
            {
                "id": id,
                "symbol": symbol,
                "long_exchange": long_exchange,
                "short_exchange": short_exchange,
                "dex_side_kind": dex_side_kind,
                "state": state,
                "opened_at": opened_at,
                "long_leg_quantity": long_leg_quantity,
                "long_leg_price": long_leg_price,
                "short_leg_quantity": short_leg_quantity,
                "short_leg_price": short_leg_price,
                "long_reference_price": long_reference_price,
                "short_reference_price": short_reference_price,
                "funding_received_usd": funding_received_usd,
                "fees_paid_usd": fees_paid_usd,
                "now": _NOW,
            },
        )
        await session.commit()


async def insert_trade(
    sf: async_sessionmaker[AsyncSession],
    *,
    position_id: str,
    symbol: str,
    long_exchange: str,
    short_exchange: str,
    opened_at: datetime,
    closed_at: datetime,
    long_entry_price: str = "100.0",
    long_exit_price: str = "101.0",
    short_entry_price: str = "100.0",
    short_exit_price: str = "100.5",
    quantity: str = "1.0",
    funding_received_usd: str = "0.10",
    realized_pnl_usd: str = "0.50",
    total_fees_usd: str = "0.05",
    close_reason: str = "target_reached",
) -> None:
    async with sf() as session:
        await session.execute(
            text(
                """
                INSERT INTO trades (
                    position_id, symbol, long_exchange, short_exchange,
                    opened_at, closed_at,
                    long_entry_price, long_exit_price,
                    short_entry_price, short_exit_price,
                    quantity, funding_received_usd, realized_pnl_usd, total_fees_usd,
                    close_reason, created_at
                ) VALUES (
                    :position_id, :symbol, :long_exchange, :short_exchange,
                    :opened_at, :closed_at,
                    :long_entry_price, :long_exit_price,
                    :short_entry_price, :short_exit_price,
                    :quantity, :funding_received_usd, :realized_pnl_usd, :total_fees_usd,
                    :close_reason, :now
                )
                """
            ),
            {
                "position_id": position_id,
                "symbol": symbol,
                "long_exchange": long_exchange,
                "short_exchange": short_exchange,
                "opened_at": opened_at,
                "closed_at": closed_at,
                "long_entry_price": long_entry_price,
                "long_exit_price": long_exit_price,
                "short_entry_price": short_entry_price,
                "short_exit_price": short_exit_price,
                "quantity": quantity,
                "funding_received_usd": funding_received_usd,
                "realized_pnl_usd": realized_pnl_usd,
                "total_fees_usd": total_fees_usd,
                "close_reason": close_reason,
                "now": _NOW,
            },
        )
        await session.commit()


# HTTP-level fixtures


@pytest.fixture
def settings_for_trading(db_url: str, tmp_path: Path) -> ApiSettings:
    # Wire only one bot mode ("live") for endpoint tests by writing a tmp
    # config_api.json. system_view artefacts point at non-existing files so its
    # endpoints just return graceful "unavailable".
    bots_config = tmp_path / "config_api.json"
    bots_config.write_bytes(
        orjson.dumps(
            {
                "bots": {
                    TEST_MODE: {
                        "state_db_url": db_url,
                        "config_path": str(tmp_path / "missing_config.json"),
                        "gate_state_path": str(tmp_path / "missing_gates.json"),
                    }
                }
            }
        )
    )
    return ApiSettings(
        bearer_token=SecretStr(TEST_TOKEN),
        bots_config_path=bots_config,
        heartbeat_path=tmp_path / "missing_heartbeat.json",
    )


@pytest_asyncio.fixture
async def app_with_trading_view(settings_for_trading: ApiSettings) -> FastAPI:
    # Schema is in place via the repo-root postgres_url fixture (alembic).
    def _trading(app: FastAPI, _c: AsyncContainer) -> None:
        app.include_router(trading_router)

    def _system(app: FastAPI, _c: AsyncContainer) -> None:
        app.include_router(system_global_router)
        app.include_router(system_bot_router)

    return create_app(
        settings_for_trading,
        view_registrars=[_trading, _system],
        extra_providers=[TradingViewProvider(), SystemViewProvider()],
    )


@pytest.fixture
def trading_client(app_with_trading_view: FastAPI) -> Iterator[TestClient]:
    with TestClient(app_with_trading_view) as c:
        yield c


async def insert_order_with_fill(
    sf: async_sessionmaker[AsyncSession],
    *,
    order_id: str,
    position_id: str,
    leg_role: str,
    exchange: str = "binance",
    symbol: str = "BTC",
    side: str = "long",
    order_type: str = "limit",
    qty: str = "1.0",
    is_maker: bool = True,
    fill_id: str | None = None,
) -> None:
    """Seeds one order + one fill linked to a position."""
    fill_id = fill_id or f"fill-{order_id}"
    async with sf() as session:
        await session.execute(
            text(
                """
                INSERT INTO orders (
                    id, client_order_id, position_id, leg_role,
                    exchange, symbol, side, order_type, quantity,
                    state, fees_paid_usd, created_at, updated_at
                ) VALUES (
                    :id, :cid, :pid, :leg_role,
                    :exchange, :symbol, :side, :order_type, :qty,
                    'filled', '0', :now, :now
                )
                """
            ),
            {
                "id": order_id,
                "cid": order_id,
                "pid": position_id,
                "leg_role": leg_role,
                "exchange": exchange,
                "symbol": symbol,
                "side": side,
                "order_type": order_type,
                "qty": qty,
                "now": _NOW,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO order_fills (
                    id, order_id, price, qty, fee_usd, fee_currency,
                    is_maker, exchange_fill_id, filled_at, created_at
                ) VALUES (
                    :id, :oid, '100', :qty, '0.01', 'USDT',
                    :is_maker, :exch_fill_id, :now, :now
                )
                """
            ),
            {
                "id": f"ofid-{order_id}",
                "oid": order_id,
                "qty": qty,
                "is_maker": is_maker,
                "exch_fill_id": fill_id,
                "now": _NOW,
            },
        )
        await session.commit()


# Re-export for convenience
__all__ = ["TEST_MODE", "insert_order_with_fill", "insert_position", "insert_trade", "orjson"]


async def insert_order(
    sf: async_sessionmaker[AsyncSession],
    *,
    order_id: str,
    position_id: str | None,
    leg_role: str,
    exchange: str = "binance",
    symbol: str = "BTCUSDT",
    side: str = "long",
    state: str = "filled",
    quantity: str = "1.0",
    fill_price: str | None = "100.0",
    filled_quantity: str | None = "1.0",
    fees_paid_usd: str = "0.0",
    fees_source: str = "exchange",
    filled_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> None:
    """Seeds one bare order row with full control over fill economics."""
    async with sf() as session:
        await session.execute(
            text(
                """
                INSERT INTO orders (
                    id, client_order_id, position_id, leg_role,
                    exchange, symbol, side, order_type, quantity,
                    state, fill_price, filled_quantity, fees_paid_usd, fees_source,
                    created_at, filled_at, updated_at
                ) VALUES (
                    :id, :cid, :pid, :leg_role,
                    :exchange, :symbol, :side, 'market', :qty,
                    :state, :fill_price, :filled_qty, :fees, :fees_source,
                    :now, :filled_at, :updated_at
                )
                """
            ),
            {
                "id": order_id,
                "cid": order_id,
                "pid": position_id,
                "leg_role": leg_role,
                "exchange": exchange,
                "symbol": symbol,
                "side": side,
                "qty": quantity,
                "state": state,
                "fill_price": fill_price,
                "filled_qty": filled_quantity,
                "fees": fees_paid_usd,
                "fees_source": fees_source,
                "now": _NOW,
                "filled_at": filled_at if filled_at is not None else _NOW - timedelta(hours=2),
                "updated_at": updated_at if updated_at is not None else _NOW - timedelta(hours=2),
            },
        )
        await session.commit()
