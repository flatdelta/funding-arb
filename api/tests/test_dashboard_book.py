"""The dry-run book on the local dashboard: what it serves, and what it refuses to."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from pydantic import BaseModel, SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api import dashboard
from api.api_platform.infrastructure.sqlalchemy_session import build_read_only_engine, build_session_factory
from api.capital_view.presentation.dtos import CapitalResponse, VenueCapitalItem
from api.funding_view.presentation.dtos import VenueCoverageItem
from api.system_view.presentation.dtos import (
    BotHealthResponse,
    EntryCandidateItem,
    EntryScanResponse,
    GateStateResponse,
    HeartbeatResponse,
)
from api.trading_view.presentation.dtos import (
    CLOSE_REASONS,
    EntryRejectionItem,
    EntryRejectionsResponse,
    OpenPositionItem,
    OpenPositionsResponse,
    PnLSummaryResponse,
    TradeItem,
    TradesResponse,
)
from bot.domain.services.entry_validator import RejectionReason
from shared.simulated_orders import SIMULATED_ORDER_ID_PREFIX


_WEB_ROOT = Path(dashboard.__file__).parent / "web"
_BOOK_PATHS = ("capital", "positions/open", "trades", "health", "config", "gates", "entry-scan", "entry-rejections")
_NOW = datetime.now(UTC)
_CONFIG = {
    "trading_mode": "dry_run",
    "max_positions": 6,
    "initial_capital": 1000,
    "dry_run_venue_balances": {"gate": 600, "aster": 400},
    "dry_run_capital_epoch": (_NOW - timedelta(days=2)).isoformat(),
}


@pytest_asyncio.fixture
async def db(postgres_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = build_read_only_engine(postgres_url)
    async with engine.begin() as conn:
        for table in ("simulated_transfers", "positions", "orders", "trades", "funding_ledger_entries"):
            await conn.execute(text(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE"))
    yield build_session_factory(engine)
    await engine.dispose()


def _settings(root: Path, url: str | None, **config: Any) -> dashboard.DashboardSettings:
    path = root / "config.json"
    path.write_text(json.dumps({**_CONFIG, **config}))
    # By its alias, the way the environment names it; None keeps the host's own value out.
    return dashboard.DashboardSettings(
        bearer_token=SecretStr("unused"),
        engine_config_path=path,
        funding_path=root / "funding_rates",
        prices_path=root / "prices_hourly",
        liquidity_path=root / "liquidity",
        DATABASE_URL=None if url is None else SecretStr(url),
    )


def _client(settings: dashboard.DashboardSettings) -> TestClient:
    return TestClient(dashboard.create_dashboard_app(settings), base_url="http://127.0.0.1:8765")


@pytest.fixture
def client(tmp_path: Path, postgres_url: str, db: async_sessionmaker[AsyncSession]) -> Iterator[TestClient]:
    with _client(_settings(tmp_path, postgres_url)) as c:
        yield c


async def _insert_order(db: async_sessionmaker[AsyncSession], exchange_order_id: str | None) -> None:
    async with db() as session:
        await session.execute(
            text(
                "INSERT INTO orders (id, client_order_id, leg_role, exchange, symbol, side, order_type, quantity,"
                " state, exchange_order_id, fees_paid_usd, created_at, updated_at)"
                " VALUES (:id, :id, 'open_long', 'gate', 'ABCUSDT', 'long', 'market', 1, 'filled', :ex, 0, :at, :at)"
            ),
            {"id": f"order-{exchange_order_id}", "ex": exchange_order_id, "at": _NOW},
        )
        await session.commit()


async def test_a_simulated_book_is_served_without_a_token(
    client: TestClient, db: async_sessionmaker[AsyncSession]
) -> None:
    await _insert_order(db, f"{SIMULATED_ORDER_ID_PREFIX}gate-1")
    await _insert_order(db, None)  # never reached the gateway
    assert client.get("/api/v1/bots").json() == {"modes": ["dry_run"]}
    for path in _BOOK_PATHS:
        assert client.get(f"/api/v1/bots/dry_run/{path}").status_code == 200, path


async def test_one_order_from_an_exchange_closes_the_whole_book(
    client: TestClient, db: async_sessionmaker[AsyncSession]
) -> None:
    await _insert_order(db, f"{SIMULATED_ORDER_ID_PREFIX}gate-1")
    await _insert_order(db, "8389765512345")
    for path in _BOOK_PATHS:
        response = client.get(f"/api/v1/bots/dry_run/{path}")
        assert response.status_code == 403, path
        assert response.json()["code"] == "real_orders"


def test_a_mode_it_does_not_serve_is_a_404(client: TestClient) -> None:
    assert client.get("/api/v1/bots/live/positions/open").status_code == 404


@pytest.mark.parametrize("trading_mode", ["live", "testnet", ""])
def test_an_engine_that_is_not_simulated_is_not_offered(tmp_path: Path, postgres_url: str, trading_mode: str) -> None:
    with _client(_settings(tmp_path, postgres_url, trading_mode=trading_mode)) as c:
        assert c.get("/api/v1/bots").json() == {"modes": []}
        assert c.get("/api/v1/bots/dry_run/capital").status_code == 404


def test_without_a_database_there_is_no_book(tmp_path: Path) -> None:
    with _client(_settings(tmp_path, None)) as c:
        assert c.get("/api/v1/bots").json() == {"modes": []}
        assert c.get("/book.html").status_code == 200


def test_the_database_address_comes_from_the_engines_own_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"trading_mode": "dry-run", "gate_state_path": "elsewhere/gates.json"}))
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://db/engine")
    monkeypatch.setenv("FUNDING_API_ENGINE_CONFIG_PATH", str(config))
    modes = dashboard.DashboardSettings(bearer_token=SecretStr("unused")).bot_modes
    assert modes["dry_run"].state_db_url == "postgresql+psycopg://db/engine"
    assert modes["dry_run"].gate_state_path == Path("elsewhere/gates.json")


def test_a_book_left_out_is_said_in_the_log(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"trading_mode": "live"}))
    warned: list[str] = []
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://db/engine")
    monkeypatch.setenv("FUNDING_API_ENGINE_CONFIG_PATH", str(config))
    monkeypatch.setattr(dashboard.uvicorn, "run", lambda app, **kwargs: None)
    monkeypatch.setattr(dashboard, "setup_logging", lambda *, level: None)
    monkeypatch.setattr(dashboard.log, "warning", lambda event, **kwargs: warned.append(event))
    dashboard.main()
    assert warned == ["dashboard_book_off"]


# The page against the API


def _script(name: str) -> str:
    return (_WEB_ROOT / name).read_text()


@pytest.mark.parametrize(
    ("script", "variable", "model"),
    [
        ("book.js", "position", OpenPositionItem),
        ("book.js", "trade", TradeItem),
        ("book.js", "venue", VenueCapitalItem),
        ("book.js", "capital", CapitalResponse),
        ("book.js", "positions", OpenPositionsResponse),
        ("book.js", "trades", TradesResponse),
        ("book.js", "totals", PnLSummaryResponse),
        ("common.js", "health", BotHealthResponse),
        ("entries.js", "scan", EntryScanResponse),
        ("entries.js", "candidate", EntryCandidateItem),
        ("entries.js", "gates", GateStateResponse),
        ("entries.js", "refused", EntryRejectionsResponse),
        ("entries.js", "refusal", EntryRejectionItem),
        ("collector.js", "daemon", HeartbeatResponse),
        ("collector.js", "coverage", VenueCoverageItem),
    ],
)
def test_every_field_the_page_reads_is_in_the_response(script: str, variable: str, model: type[BaseModel]) -> None:
    fields = set(re.findall(rf"\b{variable}\??\.([a-z_0-9]+)\b(?!\()", _script(script)))
    assert fields
    assert fields <= set(model.model_fields)


def _words(script: str, table: str) -> set[str]:
    """The keys of an object literal that turns the engine's codes into words."""
    [block] = re.findall(rf"const {table} = \{{(.*?)\n\}};", _script(script), re.DOTALL)
    return set(re.findall(r"^  (\w+):", block, re.MULTILINE))


def test_every_close_reason_has_words() -> None:
    assert _words("common.js", "WHY") == CLOSE_REASONS


def test_every_reason_not_to_open_has_words() -> None:
    bot = Path(dashboard.__file__).parents[1] / "bot"
    scan = (bot / "application/use_cases/scan_opportunities.py").read_text()
    rules = (bot / "domain/services/opportunity_filter.py").read_text()
    counters = set(re.findall(r'^ {12}"(\w+)": 0,', scan + rules, re.MULTILINE))
    checks = {name.removesuffix("_long").removesuffix("_short") for name in counters}
    assert _words("entries.js", "CHECKS") == checks | {"no_quote"}

    orchestrator = (bot / "application/services/tick_orchestrator.py").read_text()
    outcomes = set(re.findall(r'report\.outcomes\[candidate\] = \("(\w+)"', orchestrator))
    refusals = {reason.value for reason in RejectionReason}
    assert _words("entries.js", "OUTCOMES") == outcomes | refusals | {"failed", "not_reached"}


def test_words_for_a_past_refusal_do_not_quote_the_present_limits() -> None:
    [block] = re.findall(r"const OUTCOMES = \{(.*?)\n\};", _script("entries.js"), re.DOTALL)
    quoting = set(re.findall(r"^  (\w+): \(_, scan\)", block, re.MULTILINE))
    past = _words("entries.js", "PAST")
    assert quoting
    assert quoting <= past <= _words("entries.js", "OUTCOMES")
