"""Tests for DaemonSettings - JSON loading and legacy key mapping."""

from __future__ import annotations

from pathlib import Path

import orjson
import pytest

from data_daemon.application.settings import DaemonSettings


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "config.json"


class TestFromJson:
    def test_full_config(self, config_path: Path) -> None:
        config_path.write_bytes(
            orjson.dumps(
                {
                    "cex_exchanges": ["binance", "okx"],
                    "dex_exchanges": ["aster", "lighter"],
                    "data_dir": "/data",
                    "check_interval_sec": 30,
                }
            )
        )
        s = DaemonSettings.from_json(config_path)
        assert s.cex_exchanges == ("binance", "okx")
        assert s.dex_exchanges == ("aster", "lighter")
        assert s.data_dir == "/data"
        assert s.check_interval_sec == 30

    def test_legacy_key_ccxt_dex_names(self, config_path: Path) -> None:
        """Legacy config uses ``ccxt_dex_names``; should map to ``dex_exchanges``."""
        config_path.write_bytes(
            orjson.dumps(
                {
                    "cex_exchanges": ["binance"],
                    "ccxt_dex_names": ["aster", "lighter"],
                }
            )
        )
        s = DaemonSettings.from_json(config_path)
        assert s.dex_exchanges == ("aster", "lighter")

    def test_unknown_keys_ignored(self, config_path: Path) -> None:
        config_path.write_bytes(
            orjson.dumps(
                {
                    "cex_exchanges": ["binance"],
                    "some_future_key": True,
                    "another_unknown": 42,
                }
            )
        )
        s = DaemonSettings.from_json(config_path)
        assert s.cex_exchanges == ("binance",)

    def test_defaults(self, config_path: Path) -> None:
        config_path.write_text("{}")
        s = DaemonSettings.from_json(config_path)
        assert s.cex_exchanges == ("binance", "okx")
        assert s.dex_exchanges == ("aster", "lighter", "hyperliquid")
        assert s.check_interval_sec == 60
        assert s.funding_collect_interval_min == 15

    def test_frozen(self, config_path: Path) -> None:
        config_path.write_text("{}")
        s = DaemonSettings.from_json(config_path)
        with pytest.raises(AttributeError):
            s.check_interval_sec = 99  # type: ignore[misc]
