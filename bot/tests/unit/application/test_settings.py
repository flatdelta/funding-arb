"""Tests for AppSettings trading_mode / dry_run reconciliation."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.application.settings import (
    AppSettings,
    DatabaseSettings,
    DataSettings,
    TelegramSettings,
)
from bot.application.trading_mode import TradingMode
from bot.domain.value_objects.symbol import Exchange


def _kwargs(**overrides):
    base = {
        "max_positions": 3,
        "max_per_exchange": 2,
        "cooldown_same_symbol_sec": 0,
        "position_size_usd": Decimal("600"),
        "leverage": Decimal("3"),
        "scan_interval_sec": 60,
        "monitor_interval_sec": 30,
        "trading_dex": (Exchange("aster"),),
        "trading_cex": (Exchange("binance"),),
        "log_file": "logs/bot.log",
        "min_live_spread_hourly": Decimal("0.0001"),
        "min_entry_score": Decimal("0.4"),
        "telegram": TelegramSettings(),
        "data": DataSettings(),
        "database": DatabaseSettings(),
    }
    base.update(overrides)
    return base


class TestAutoReconcile:
    def test_dry_run_true_defaults_to_dry_run_mode(self) -> None:
        """Legacy call site: dry_run=True, trading_mode unspecified."""
        s = AppSettings(dry_run=True, **_kwargs())
        assert s.trading_mode is TradingMode.DRY_RUN

    def test_dry_run_false_auto_upgrades_to_live(self) -> None:
        """Legacy call site: dry_run=False, trading_mode unspecified (default DRY_RUN)."""
        s = AppSettings(dry_run=False, **_kwargs())
        assert s.trading_mode is TradingMode.LIVE


class TestStrictConsistency:
    """When both flags are passed, they must agree."""

    def test_dry_run_true_with_live_mode_raises(self) -> None:
        with pytest.raises(ValueError, match="inconsistent"):
            AppSettings(dry_run=True, trading_mode=TradingMode.LIVE, **_kwargs())

    def test_dry_run_true_with_testnet_mode_raises(self) -> None:
        with pytest.raises(ValueError, match="inconsistent"):
            AppSettings(dry_run=True, trading_mode=TradingMode.TESTNET, **_kwargs())

    def test_dry_run_false_with_testnet_mode_accepted(self) -> None:
        # dry_run=False + trading_mode=TESTNET is coherent: testnet places real
        # orders (just against testnet endpoints), so dry_run=False is right.
        s = AppSettings(dry_run=False, trading_mode=TradingMode.TESTNET, **_kwargs())
        assert s.trading_mode is TradingMode.TESTNET

    def test_dry_run_true_with_dry_run_mode_accepted(self) -> None:
        s = AppSettings(dry_run=True, trading_mode=TradingMode.DRY_RUN, **_kwargs())
        assert s.trading_mode is TradingMode.DRY_RUN


class TestExplicitTradingMode:
    @pytest.mark.parametrize(
        "mode, expected_dry_run",
        [
            (TradingMode.DRY_RUN, True),
            (TradingMode.TESTNET, False),
            (TradingMode.LIVE, False),
        ],
    )
    def test_all_modes_accepted_with_coherent_flag(self, mode, expected_dry_run) -> None:
        s = AppSettings(dry_run=expected_dry_run, trading_mode=mode, **_kwargs())
        assert s.trading_mode is mode
        assert s.dry_run is expected_dry_run


class TestNonEnumTradingModeRejected:
    def test_string_trading_mode_rejected(self) -> None:
        with pytest.raises(ValueError, match="trading_mode must be a TradingMode"):
            AppSettings(
                dry_run=True,
                trading_mode="dry_run",
                **_kwargs(),  # type: ignore[arg-type]
            )


class TestMaxBasisDeteriorationValidation:
    def test_negative_max_basis_deterioration_pct_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_basis_deterioration_pct must be >= 0"):
            AppSettings(
                dry_run=True,
                max_basis_deterioration_pct=Decimal("-0.001"),
                **_kwargs(),
            )

    def test_zero_max_basis_deterioration_pct_accepted(self) -> None:
        # Zero is the documented "disable the check" value.
        s = AppSettings(
            dry_run=True,
            max_basis_deterioration_pct=Decimal("0"),
            **_kwargs(),
        )
        assert s.max_basis_deterioration_pct == Decimal("0")


class TestAllowCexCex:
    def test_defaults_to_false(self) -> None:
        assert AppSettings(dry_run=True, **_kwargs()).allow_cex_cex is False

    def test_empty_trading_dex_without_flag_still_errors(self) -> None:
        # validate() runs in __post_init__ and raises.
        with pytest.raises(ValueError, match="trading_dex"):
            AppSettings(dry_run=True, **_kwargs(trading_dex=()))

    def test_empty_trading_dex_with_flag_is_valid(self) -> None:
        s = AppSettings(dry_run=True, **_kwargs(trading_dex=(), allow_cex_cex=True))
        assert s.allow_cex_cex is True


class TestEntryPriceCapValidation:
    def test_negative_floor_rejected(self) -> None:
        with pytest.raises(ValueError, match="entry_price_cap_min_bps must be >= 0"):
            AppSettings(dry_run=True, entry_price_cap_min_bps=Decimal("-1"), **_kwargs())

    def test_negative_multiple_rejected(self) -> None:
        with pytest.raises(ValueError, match="entry_price_cap_half_spread_multiple must be >= 0"):
            AppSettings(dry_run=True, entry_price_cap_half_spread_multiple=Decimal("-1"), **_kwargs())

    def test_non_positive_override_rejected(self) -> None:
        with pytest.raises(ValueError, match=r"entry_price_cap_bps\['aster'\] must be > 0"):
            AppSettings(dry_run=True, entry_price_cap_bps={"aster": Decimal("0")}, **_kwargs())

    def test_valid_knobs_accepted(self) -> None:
        s = AppSettings(
            dry_run=True,
            entry_price_cap_enabled=True,
            entry_price_cap_bps={"aster": Decimal("40")},
            **_kwargs(),
        )
        assert s.entry_price_cap_enabled is True
