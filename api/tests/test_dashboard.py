"""The local dashboard: what it serves, and to whom."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api import dashboard
from api.api_platform.application.settings import ApiSettings
from api.funding_view.presentation.dtos import SpreadsResponse, VenueCoverageResponse
from data_daemon.domain.models import FundingRateRecord
from data_daemon.infrastructure.persistence.parquet_writer import ParquetMarketDataWriter
from shared.json_contracts import DAEMON_HEARTBEAT_FILENAME
from shared.market_data_schema import FUNDING_RATES_DIRNAME, LIQUIDITY_DIRNAME, PRICES_HOURLY_DIRNAME


_WEB_ROOT = Path(dashboard.__file__).parent / "web"
_PAGES = [
    ("index.html", "app.js"),
    ("book.html", "book.js"),
    ("entries.html", "entries.js"),
    ("collector.html", "collector.js"),
]
_LINKS = {"style.css", "mark.svg", "./", "book.html", "entries.html", "collector.html"}
_RATES = {"okx": -0.0004, "gate": 0.0001, "hyperliquid": 0.0006, "apex": 0.04}
_PRICES = {"okx": 100.0, "gate": 100.2, "hyperliquid": 100.5, "apex": 50.0}


def _settings(root: Path, **extra: Any) -> ApiSettings:
    return ApiSettings(
        bearer_token=SecretStr("unused"),
        funding_path=root / FUNDING_RATES_DIRNAME,
        prices_path=root / PRICES_HOURLY_DIRNAME,
        liquidity_path=root / LIQUIDITY_DIRNAME,
        heartbeat_path=root / DAEMON_HEARTBEAT_FILENAME,
        **extra,
    )


@pytest.fixture
def app(tmp_path: Path) -> FastAPI:
    now = datetime.now(UTC)
    writer = ParquetMarketDataWriter(str(tmp_path))
    writer.initialize()
    writer.append_funding_rates(
        [
            FundingRateRecord(
                timestamp=now - timedelta(minutes=2),
                symbol="ABCUSDT",
                exchange=exchange,
                rate=rate,
                rate_8h=rate,
                interval_hours=8,
            )
            for exchange, rate in _RATES.items()
        ]
    )
    (tmp_path / "latest_prices.json").write_text(
        json.dumps(
            {
                "ts": now.isoformat(),
                "prices": [{"symbol": "ABCUSDT", "exchange": e, "price": p} for e, p in _PRICES.items()],
            }
        )
    )
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"min_rate_history_hours": 14.0}))
    return dashboard.create_dashboard_app(_settings(tmp_path, engine_config_path=config))


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        yield c


def test_the_endpoint_answers_without_a_token(client: TestClient) -> None:
    response = client.get("/api/v1/funding/spreads")
    assert response.status_code == 200
    body = SpreadsResponse.model_validate(response.json())  # the documented schema is the served one
    [item] = body.items
    assert (item.long_exchange, item.short_exchange) == ("okx", "hyperliquid")
    assert item.price_gap == pytest.approx(0.004988, rel=1e-3)
    assert body.price_mismatches == 1  # apex trades something else under this ticker
    assert body.required_history_hours == 14.0


def test_filters_reach_the_interactor(client: TestClient) -> None:
    response = client.get("/api/v1/funding/spreads", params={"exchanges": ["okx", "gate"]})
    assert response.json()["items"][0]["short_exchange"] == "gate"
    response = client.get("/api/v1/funding/spreads", params={"exchanges": ["okx", "gate"], "dex_to_cex_only": True})
    assert response.json()["items"] == []


def test_the_collector_page_gets_its_three_answers(client: TestClient) -> None:
    daemon = client.get("/api/v1/health/daemon", params={"errors_window": "24h"})
    assert daemon.json()["ts"] is None  # no heartbeat in this data set
    sources = {item["source"]: item["status"] for item in client.get("/api/v1/health/freshness").json()["items"]}
    assert sources["funding"] == "ok"
    venues = VenueCoverageResponse.model_validate(client.get("/api/v1/funding/venues").json()).items
    assert {v.exchange: (v.is_dex, v.markets, v.priced) for v in venues} == {
        "apex": (True, 1, 1),
        "gate": (False, 1, 1),
        "hyperliquid": (True, 1, 1),
        "okx": (False, 1, 1),
    }


def test_no_dataset_yet_is_a_503_the_page_can_wait_on(tmp_path: Path) -> None:
    with TestClient(dashboard.create_dashboard_app(_settings(tmp_path / "none")), base_url="http://localhost") as c:
        assert c.get("/api/v1/funding/spreads").status_code == 503


def test_another_host_name_is_refused(app: FastAPI) -> None:
    # A page elsewhere that points its own name at 127.0.0.1.
    with TestClient(app, base_url="http://attacker.example") as c:
        assert c.get("/api/v1/funding/spreads").status_code == 400
        assert c.get("/").status_code == 400


def test_nothing_else_of_the_api_is_exposed(client: TestClient) -> None:
    assert client.get("/api/v1/_alive").status_code == 200
    assert client.get("/api/v1/bots").json() == {"modes": []}  # no database was named
    for path in ("/api/v1/funding/snapshot", "/api/v1/treasury/balances", "/docs", "/openapi.json"):
        assert client.get(path).status_code == 404, path


@pytest.mark.parametrize(("path", "script"), [("", "app.js"), *_PAGES[1:]])
def test_each_page_and_everything_it_loads_are_served(client: TestClient, path: str, script: str) -> None:
    page = client.get(f"/{path}")
    assert page.status_code == 200
    assert "default-src 'self'" in page.headers["content-security-policy"]
    links = set(re.findall(r'(?:href|src)="([^"#]+)"', page.text))
    assert links == {script} | _LINKS
    for name in links | {"common.js"}:
        assert client.get(f"/{name}").status_code == 200, name


def test_the_pages_work_offline_and_under_their_own_policy() -> None:
    """Nothing from another origin, and nothing inline that the policy blocks."""
    sources = {path.name: path.read_text() for path in _WEB_ROOT.iterdir() if path.suffix != ".svg"}
    assert set(sources) == {name for pair in _PAGES for name in pair} | {"common.js", "style.css"}
    for name, source in sources.items():
        assert not re.search(r"https?://", source), name
        assert "innerHTML" not in source, name
        if name.endswith(".html"):
            assert not re.search(r"\sstyle=|\son\w+=|<style|<script(?![^>]*\ssrc=)", source), name


@pytest.mark.parametrize(("page", "script"), _PAGES)
def test_every_element_a_script_looks_up_exists(page: str, script: str) -> None:
    source = (_WEB_ROOT / script).read_text() + (_WEB_ROOT / "common.js").read_text()
    wanted = set(re.findall(r"(?:\$|say)\('([\w-]+)'", source))
    assert wanted
    assert wanted <= set(re.findall(r'id="([\w-]+)"', (_WEB_ROOT / page).read_text()))


@pytest.mark.parametrize(("page", "script"), _PAGES)
def test_a_script_imports_only_what_the_shared_file_exports(page: str, script: str) -> None:
    [names] = re.findall(r"import \{(.*?)\} from './common.js'", (_WEB_ROOT / script).read_text(), re.DOTALL)
    exported = re.findall(
        r"^export (?:const|class|(?:async )?function) ([\w$]+)", (_WEB_ROOT / "common.js").read_text(), re.MULTILINE
    )
    assert {name.strip() for name in names.split(",") if name.strip()} <= set(exported)


@pytest.mark.parametrize(
    ("page", "columns"), [("index.html", 8), ("book.html", 25), ("entries.html", 16), ("collector.html", 13)]
)
def test_every_column_header_has_a_hint(page: str, columns: int) -> None:
    html = (_WEB_ROOT / page).read_text()
    headers = re.findall(r'<th scope="col" role="columnheader"[^>]*>', html)
    hints = [re.search(r'data-hint="([\w-]+)"', header) for header in headers]
    assert len(headers) == columns
    assert all(hints), headers
    assert {hint[1] for hint in hints if hint} <= set(re.findall(r'<dd id="([\w-]+)"', html))


def _luminance(colour: str) -> float:
    channels = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    red, green, blue = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


@pytest.mark.parametrize("theme", [0, 1], ids=["light", "dark"])
@pytest.mark.parametrize(
    ("name", "least"),
    [("ink", 4.5), ("muted", 4.5), ("long", 3.0), ("short", 3.0), ("other", 3.0), ("focus", 3.0)],
)
def test_every_colour_is_readable_on_both_surfaces(name: str, least: float, theme: int) -> None:
    """WCAG AA: 4.5 for text, 3 for marks, on the page and on a hovered row."""
    css = (_WEB_ROOT / "style.css").read_text()
    pairs = dict(re.findall(r"--(\w+): light-dark\(([^)]+)\)", css))
    colours = {key: value.split(", ")[theme] for key, value in pairs.items()}
    for surface in ("bg", "raised"):
        lighter, darker = sorted((_luminance(colours[name]), _luminance(colours[surface])), reverse=True)
        assert (lighter + 0.05) / (darker + 0.05) >= least, surface


def test_every_sortable_column_is_a_field_of_the_response(client: TestClient) -> None:
    fields = set(client.get("/api/v1/funding/spreads").json()["items"][0])
    columns = set(re.findall(r'data-sort="(\w+)"', (_WEB_ROOT / "index.html").read_text()))
    assert columns
    assert columns <= fields


def test_main_listens_where_the_settings_say(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setenv("FUNDING_API_PORT", "9001")
    monkeypatch.delenv("FUNDING_API_HOST", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(dashboard.uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(dashboard, "setup_logging", lambda *, level: None)
    dashboard.main()
    assert calls[0]["host"] == "127.0.0.1"
    assert calls[0]["port"] == 9001
