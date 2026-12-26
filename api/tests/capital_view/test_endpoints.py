"""Dry_run's capital and its movements, through the real app wiring."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import orjson
import pytest
import pytest_asyncio
from dishka import AsyncContainer
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text

from api.api_platform.application.settings import ApiSettings
from api.api_platform.infrastructure.sqlalchemy_session import build_read_only_engine, build_session_factory
from api.api_platform.presentation.app import create_app
from api.capital_view.application.di import CapitalViewProvider
from api.capital_view.presentation.router import capital_router
from api.trading_view.application.di import TradingViewProvider


TEST_TOKEN = "test-bearer-token-fixture"
EPOCH = datetime.now(UTC) - timedelta(days=1)
SEEDS = {"binance": "4000.00", "kucoin": "0.00", "aster": "1000.00"}


def _settings(tmp_path: Path, db_url: str, *, seeded: bool) -> ApiSettings:
    config_path = tmp_path / "config.dry_run.json"
    payload: dict = {"initial_capital": 9000}
    if seeded:
        payload["dry_run_venue_balances"] = SEEDS
        payload["dry_run_capital_epoch"] = EPOCH.isoformat()
    config_path.write_bytes(orjson.dumps(payload))

    bots_config = tmp_path / "config_api.json"
    bots_config.write_bytes(
        orjson.dumps(
            {
                "bots": {
                    "dry_run": {
                        "state_db_url": db_url,
                        "config_path": str(config_path),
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


def _app(settings: ApiSettings) -> FastAPI:
    def _capital(app: FastAPI, _c: AsyncContainer) -> None:
        app.include_router(capital_router)

    return create_app(
        settings,
        view_registrars=[_capital],
        extra_providers=[TradingViewProvider(), CapitalViewProvider()],
    )


@pytest_asyncio.fixture
async def db(postgres_url: str):
    engine = build_read_only_engine(postgres_url)
    async with engine.begin() as conn:
        for table in ("simulated_transfers", "positions", "orders", "funding_ledger_entries"):
            await conn.execute(text(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE"))
    yield build_session_factory(engine)
    await engine.dispose()


@pytest.fixture
def client(postgres_url: str, db, tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(_app(_settings(tmp_path, postgres_url, seeded=True))) as c:
        yield c


@pytest.fixture
def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}"}


class TestAvailability:
    def test_unauthenticated_is_401(self, client: TestClient) -> None:
        assert client.get("/api/v1/bots/dry_run/capital").status_code == 401

    def test_a_mode_without_books_says_so(self, postgres_url: str, db, tmp_path: Path, auth) -> None:
        with TestClient(_app(_settings(tmp_path, postgres_url, seeded=False))) as unseeded:
            for path in ("capital", "movements"):
                response = unseeded.get(f"/api/v1/bots/dry_run/{path}", headers=auth)
                assert response.status_code == 404
                assert "treasury" in response.json()["error"]


class TestCapital:
    def test_seeds_alone_when_nothing_has_traded(self, client: TestClient, auth) -> None:
        body = client.get("/api/v1/bots/dry_run/capital", headers=auth).json()

        assert Decimal(body["total_equity_usd"]) == Decimal(5000)
        by_venue = {v["venue"]: v for v in body["venues"]}
        assert Decimal(by_venue["binance"]["equity_usd"]) == Decimal(4000)
        assert Decimal(by_venue["kucoin"]["free_margin_usd"]) == Decimal(0)

    @pytest.mark.asyncio
    async def test_a_movement_moves_both_ends_and_names_its_cost(self, client: TestClient, db, auth) -> None:
        async with db() as session:
            await session.execute(
                text(
                    "INSERT INTO simulated_transfers (id, idempotency_key, source_venue, dest_venue, currency,"
                    " sent_usd, delivered_usd, hops, state, planned_at, arrives_at, symbol)"
                    " VALUES ('t1', 'kucoin-2026', 'binance', 'kucoin', 'USDT', 361.50, 360.00, 1,"
                    " 'settled', :at, :at, 'ONGUSDT')"
                ),
                {"at": datetime.now(UTC) - timedelta(minutes=30)},
            )
            await session.commit()

        capital = {v["venue"]: v for v in client.get("/api/v1/bots/dry_run/capital", headers=auth).json()["venues"]}
        movements = client.get("/api/v1/bots/dry_run/movements", headers=auth).json()

        # The source is out the whole amount it sent, lane fee included.
        assert Decimal(capital["binance"]["transferred_usd"]) == Decimal("-361.50")
        assert Decimal(capital["kucoin"]["transferred_usd"]) == Decimal("360.00")
        assert Decimal(movements["items"][0]["cost_usd"]) == Decimal("1.50")
        assert movements["items"][0]["symbol"] == "ONGUSDT"
        assert Decimal(movements["total_cost_usd"]) == Decimal("1.50")

    @pytest.mark.asyncio
    async def test_money_still_on_a_rail_has_left_but_not_arrived(self, client: TestClient, db, auth) -> None:
        async with db() as session:
            await session.execute(
                text(
                    "INSERT INTO simulated_transfers (id, idempotency_key, source_venue, dest_venue, currency,"
                    " sent_usd, delivered_usd, hops, state, planned_at, arrives_at)"
                    " VALUES ('t2', 'kucoin-later', 'binance', 'kucoin', 'USDT', 361.50, 360.00, 1,"
                    " 'in_flight', :now, :later)"
                ),
                {"now": datetime.now(UTC), "later": datetime.now(UTC) + timedelta(hours=1)},
            )
            await session.commit()

        capital = {v["venue"]: v for v in client.get("/api/v1/bots/dry_run/capital", headers=auth).json()["venues"]}

        assert Decimal(capital["binance"]["transferred_usd"]) == Decimal("-361.50")
        assert Decimal(capital["kucoin"]["transferred_usd"]) == Decimal(0)

        whole = client.get("/api/v1/bots/dry_run/capital", headers=auth).json()
        assert Decimal(whole["in_transit_usd"]) == Decimal(360)
        assert Decimal(whole["transfer_cost_usd"]) == Decimal("1.50")  # the money on its way is not lost
        assert Decimal(whole["result_usd"]) == Decimal("-1.50")

    @pytest.mark.asyncio
    async def test_a_transfer_older_than_the_epoch_is_already_in_the_seed(self, client: TestClient, db, auth) -> None:
        async with db() as session:
            await session.execute(
                text(
                    "INSERT INTO simulated_transfers (id, idempotency_key, source_venue, dest_venue, currency,"
                    " sent_usd, delivered_usd, hops, state, planned_at, arrives_at)"
                    " VALUES ('t0', 'before-the-seed', 'binance', 'kucoin', 'USDT', 500, 498, 1, 'settled', :at, :at)"
                ),
                {"at": EPOCH - timedelta(hours=3)},
            )
            await session.commit()

        capital = client.get("/api/v1/bots/dry_run/capital", headers=auth).json()

        assert Decimal(capital["total_equity_usd"]) == Decimal(5000)
        assert {Decimal(v["transferred_usd"]) for v in capital["venues"]} == {Decimal(0)}

    @pytest.mark.asyncio
    async def test_the_result_is_the_sum_of_its_parts(self, client: TestClient, db, auth) -> None:
        async with db() as session:
            at = {"at": datetime.now(UTC) - timedelta(hours=1)}
            await session.execute(
                text(
                    "INSERT INTO positions (id, symbol, long_exchange, short_exchange, dex_side_kind, state, opened_at,"
                    " closed_at, long_leg_exchange, long_leg_quantity, long_leg_price, short_leg_exchange,"
                    " short_leg_quantity, short_leg_price, long_exit_price, short_exit_price, funding_received_usd,"
                    " fees_paid_usd, created_at, updated_at)"
                    " VALUES ('p1', 'ABCUSDT', 'aster', 'binance', 'dex', 'closed', :at, :at, 'aster', 10, 100,"
                    " 'binance', -10, 100, 103, 101, 7, 2, :at, :at)"
                ),
                at,
            )
            await session.execute(
                text(
                    "INSERT INTO funding_ledger_entries (position_id, exchange, recorded_amount_usd, recorded_at)"
                    " VALUES ('p1', 'aster', 7, :at)"
                ),
                at,
            )
            await session.execute(
                text(
                    "INSERT INTO orders (id, client_order_id, position_id, leg_role, exchange, symbol, side, order_type,"
                    " quantity, filled_quantity, state, fees_paid_usd, created_at, updated_at) VALUES ('o1', 'o1', 'p1',"
                    " 'open_long', 'aster', 'ABCUSDT', 'long', 'market', 10, 10, 'filled', 2, :at, :at)"
                ),
                at,
            )
            await session.commit()

        capital = client.get("/api/v1/bots/dry_run/capital", headers=auth).json()

        parts = {k: Decimal(capital[f"{k}_usd"]) for k in ("price", "funding", "fees", "transfer_cost", "result")}
        assert parts == {"price": 20, "funding": 7, "fees": 2, "transfer_cost": 0, "result": 25}
        assert Decimal(capital["start_usd"]) == Decimal(5000)
        assert Decimal(capital["total_equity_usd"]) == Decimal(5025)
