"""ConfigSnapshotReader unit tests - whitelist enforcement is the key boundary."""

from __future__ import annotations

from pathlib import Path

import orjson

from api.system_view.infrastructure.config_reader import ConfigSnapshotReader
from api.tests.system_view.conftest import TEST_MODE, make_config_registry


def _read(path: Path):
    return ConfigSnapshotReader(make_config_registry(path)).read(TEST_MODE)


def test_returns_only_whitelisted_keys(tmp_path: Path) -> None:
    path = tmp_path / "config.live.json"
    path.write_bytes(
        orjson.dumps(
            {
                "position_size_usd": 250,
                "leverage": 1,
                "secret_thing": "abc123",  # pragma: allowlist secret
                "binance_api_key": "must-not-leak",  # pragma: allowlist secret
            }
        )
    )
    view = _read(path)
    assert view.available is True
    assert "position_size_usd" in view.knobs
    assert "leverage" in view.knobs
    assert "secret_thing" not in view.knobs
    assert "binance_api_key" not in view.knobs


def test_returns_unavailable_when_missing(tmp_path: Path) -> None:
    view = _read(tmp_path / "nope.json")
    assert view.available is False
    assert view.knobs == {}


def test_returns_unavailable_when_malformed(tmp_path: Path) -> None:
    path = tmp_path / "config.live.json"
    path.write_text("not json")
    view = _read(path)
    assert view.available is False


def test_returns_unavailable_when_root_not_object(tmp_path: Path) -> None:
    path = tmp_path / "config.live.json"
    path.write_bytes(orjson.dumps([1, 2, 3]))
    view = _read(path)
    assert view.available is False


def test_partial_config_returns_present_subset(tmp_path: Path) -> None:
    path = tmp_path / "config.live.json"
    path.write_bytes(orjson.dumps({"leverage": 2}))
    view = _read(path)
    assert view.available is True
    assert view.knobs == {"leverage": 2}


def test_surfaces_both_traded_venue_lists(tmp_path: Path) -> None:
    # The dashboard needs this bot's venues (not the daemon's full coverage) to
    # render per-mode exchange lists - both DEX and CEX must pass.
    path = tmp_path / "config.live.json"
    path.write_bytes(
        orjson.dumps(
            {
                "trading_dex": ["aster"],
                "trading_cex": ["binance", "okx", "bybit", "bitget"],
            }
        )
    )
    view = _read(path)
    assert view.available is True
    assert view.knobs["trading_dex"] == ["aster"]
    assert view.knobs["trading_cex"] == ["binance", "okx", "bybit", "bitget"]
