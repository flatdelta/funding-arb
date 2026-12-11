"""Tests for TradingMode enum and its properties."""

from __future__ import annotations

import pytest

from bot.application.trading_mode import TradingMode


class TestProperties:
    @pytest.mark.parametrize(
        "mode, is_dry_run, places_real, uses_real_funds",
        [
            (TradingMode.DRY_RUN, True, False, False),
            (TradingMode.TESTNET, False, True, False),
            (TradingMode.LIVE, False, True, True),
        ],
    )
    def test_flags(self, mode, is_dry_run, places_real, uses_real_funds) -> None:
        assert mode.is_dry_run is is_dry_run
        assert mode.places_real_orders is places_real
        assert mode.uses_real_funds is uses_real_funds

    def test_credential_suffix(self) -> None:
        assert TradingMode.DRY_RUN.credential_suffix == ""
        assert TradingMode.TESTNET.credential_suffix == "_TESTNET"
        assert TradingMode.LIVE.credential_suffix == ""


class TestFromStr:
    @pytest.mark.parametrize(
        "s, expected",
        [
            ("dry_run", TradingMode.DRY_RUN),
            ("dry-run", TradingMode.DRY_RUN),
            ("dryrun", TradingMode.DRY_RUN),
            ("DRY_RUN", TradingMode.DRY_RUN),
            ("shadow", TradingMode.DRY_RUN),
            ("paper", TradingMode.DRY_RUN),
            ("testnet", TradingMode.TESTNET),
            ("TESTNET", TradingMode.TESTNET),
            ("test", TradingMode.TESTNET),
            ("demo", TradingMode.TESTNET),
            ("sandbox", TradingMode.TESTNET),
            ("live", TradingMode.LIVE),
            ("LIVE", TradingMode.LIVE),
            ("prod", TradingMode.LIVE),
            ("production", TradingMode.LIVE),
            ("real", TradingMode.LIVE),
            ("  live  ", TradingMode.LIVE),
        ],
    )
    def test_accepts_known_aliases(self, s, expected) -> None:
        assert TradingMode.from_str(s) is expected

    @pytest.mark.parametrize("s", ["", "unknown", "mainnet", "none", "foo"])
    def test_rejects_unknown_values(self, s) -> None:
        with pytest.raises(ValueError, match="unknown trading_mode"):
            TradingMode.from_str(s)


class TestSerialisation:
    """StrEnum values can be compared with strings for JSON roundtrip."""

    def test_str_values(self) -> None:
        assert TradingMode.DRY_RUN.value == "dry_run"
        assert TradingMode.TESTNET.value == "testnet"
        assert TradingMode.LIVE.value == "live"

    def test_roundtrip_via_str(self) -> None:
        for mode in TradingMode:
            assert TradingMode.from_str(mode.value) is mode
