"""Tests for credential validator and startup banner."""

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
from bot.infrastructure.config.validator import (
    MissingCredentialsError,
    required_env_vars,
    startup_banner,
    validate_credentials,
)


# Fake credential placeholders
# These are not real.

_FAKE_KEY = "fake-key"  # pragma: allowlist secret
_FAKE_SECRET = "fake-secret"  # pragma: allowlist secret
_FAKE_PASS = "fake-passphrase"  # pragma: allowlist secret
_FAKE_USER_ADDRESS = "fake-user-address"  # pragma: allowlist secret
_FAKE_AGENT_ADDRESS = "fake-agent-address"  # pragma: allowlist secret
_FAKE_AGENT_PRIVATE_KEY = "fake-agent-private-key"  # pragma: allowlist secret
# Longer placeholders for banner-masking tests, where we verify only the last 4
# characters survive redaction.
_SAMPLE_LONG = "abcd1234efgh5678"  # pragma: allowlist secret
_SAMPLE_OKX = "okxkey123"  # pragma: allowlist secret
_SAMPLE_ASTER = "asterkey"  # pragma: allowlist secret
_SAMPLE_LIGHTER = "lighter"  # pragma: allowlist secret
_SAMPLE_SHORT = "abc"  # pragma: allowlist secret
_SAMPLE_TINY = "k"  # pragma: allowlist secret


def _make_settings(mode: TradingMode = TradingMode.DRY_RUN) -> AppSettings:
    return AppSettings(
        dry_run=(mode is TradingMode.DRY_RUN),
        trading_mode=mode,
        max_positions=3,
        max_per_exchange=2,
        cooldown_same_symbol_sec=0,
        position_size_usd=Decimal("600"),
        leverage=Decimal("3"),
        scan_interval_sec=60,
        monitor_interval_sec=30,
        trading_dex=(Exchange("aster"), Exchange("lighter")),
        trading_cex=(Exchange("binance"), Exchange("okx")),
        log_file="logs/bot.log",
        min_live_spread_hourly=Decimal("0.0001"),
        min_entry_score=Decimal("0.4"),
        telegram=TelegramSettings(),
        data=DataSettings(),
        database=DatabaseSettings(),
    )


def _env_for(
    exchanges: list[str],
    *,
    testnet: bool = False,
    passphrase_for: tuple[str, ...] = ("okx",),
    user_address_for: tuple[str, ...] = ("aster",),
    private_key_for: tuple[str, ...] = ("lighter",),
    key: str = _FAKE_KEY,
    secret: str = _FAKE_SECRET,
    passphrase: str = _FAKE_PASS,
    user_address: str = _FAKE_USER_ADDRESS,
    agent_address: str = _FAKE_AGENT_ADDRESS,
    agent_private_key: str = _FAKE_AGENT_PRIVATE_KEY,
) -> dict[str, str]:
    """Build a credentials env dict without inline `"KEY": "value"` literals."""
    suffix = "_TESTNET" if testnet else ""
    env: dict[str, str] = {}
    for ex in exchanges:
        prefix = ex.upper() + suffix
        env[prefix + "_API_KEY"] = key
        env[prefix + "_API_SECRET"] = secret
        if ex in passphrase_for:
            env[prefix + "_API_PASSPHRASE"] = passphrase
        if ex in user_address_for:
            env[prefix + "_USER_ADDRESS"] = user_address
            env[prefix + "_AGENT_ADDRESS"] = agent_address
            env[prefix + "_AGENT_PRIVATE_KEY"] = agent_private_key
        if ex in private_key_for:
            env[prefix + "_PRIVATE_KEY"] = agent_private_key
            env[prefix + "_ACCOUNT_INDEX"] = "0"
            env[prefix + "_API_KEY_INDEX"] = "0"
    return env


_ALL_EXCHANGES = ["aster", "lighter", "binance", "okx"]


# required_env_vars


class TestRequiredEnvVars:
    def test_dry_run_requires_nothing(self) -> None:
        assert (
            required_env_vars(
                mode=TradingMode.DRY_RUN,
                exchanges=[Exchange("binance"), Exchange("okx")],
            )
            == []
        )

    def test_live_requires_key_and_secret_per_exchange(self) -> None:
        vars_ = required_env_vars(
            mode=TradingMode.LIVE,
            exchanges=[Exchange("binance"), Exchange("aster")],
        )
        assert "BINANCE_API_KEY" in vars_
        assert "BINANCE_API_SECRET" in vars_
        assert "BINANCE_API_PASSPHRASE" not in vars_
        assert "ASTER_API_PASSPHRASE" not in vars_
        assert "OKX_USER_ADDRESS" not in vars_
        assert "OKX_AGENT_ADDRESS" not in vars_
        assert "OKX_AGENT_PRIVATE_KEY" not in vars_
        assert "BINANCE_USER_ADDRESS" not in vars_
        assert "BINANCE_AGENT_ADDRESS" not in vars_
        assert "BINANCE_AGENT_PRIVATE_KEY" not in vars_

    def test_live_requires_okx_passphrase(self) -> None:
        vars_ = required_env_vars(
            mode=TradingMode.LIVE,
            exchanges=[Exchange("okx")],
        )
        assert "OKX_API_KEY" in vars_
        assert "OKX_API_SECRET" in vars_
        assert "OKX_API_PASSPHRASE" in vars_

    def test_live_requires_aster_user_address(self) -> None:
        vars_ = required_env_vars(
            mode=TradingMode.LIVE,
            exchanges=[Exchange("aster")],
        )
        assert "ASTER_USER_ADDRESS" in vars_
        assert "ASTER_AGENT_ADDRESS" in vars_
        assert "ASTER_AGENT_PRIVATE_KEY" in vars_

    def test_live_requires_hyperliquid_user_address(self) -> None:
        """HL uses the same signer-pattern envs as Aster (master address + agent address + agent PK)."""
        vars_ = required_env_vars(
            mode=TradingMode.LIVE,
            exchanges=[Exchange("hyperliquid")],
        )
        assert "HYPERLIQUID_USER_ADDRESS" in vars_
        assert "HYPERLIQUID_AGENT_ADDRESS" in vars_
        assert "HYPERLIQUID_AGENT_PRIVATE_KEY" in vars_
        assert "HYPERLIQUID_API_KEY" not in vars_

    def test_testnet_uses_testnet_suffix(self) -> None:
        vars_ = required_env_vars(
            mode=TradingMode.TESTNET,
            exchanges=[Exchange("binance"), Exchange("okx"), Exchange('aster')],
        )
        assert "BINANCE_TESTNET_API_KEY" in vars_
        assert "BINANCE_TESTNET_API_SECRET" in vars_
        assert "OKX_TESTNET_API_KEY" in vars_
        assert "OKX_TESTNET_API_PASSPHRASE" in vars_
        assert "BINANCE_API_KEY" not in vars_
        assert "OKX_API_PASSPHRASE" not in vars_
        assert "ASTER_USER_ADDRESS" not in vars_
        assert "ASTER_AGENT_ADDRESS" not in vars_
        assert "ASTER_AGENT_PRIVATE_KEY" not in vars_


# validate_credentials


class TestValidateCredentials:
    def test_dry_run_passes_with_empty_env(self) -> None:
        settings = _make_settings(TradingMode.DRY_RUN)
        validate_credentials(settings, environ={})

    def test_live_fails_on_empty_env(self) -> None:
        settings = _make_settings(TradingMode.LIVE)
        with pytest.raises(MissingCredentialsError) as ei:
            validate_credentials(settings, environ={})
        assert ei.value.mode is TradingMode.LIVE
        assert "BINANCE_API_KEY" in ei.value.missing
        assert "OKX_API_PASSPHRASE" in ei.value.missing
        assert "ASTER_USER_ADDRESS" in ei.value.missing

    def test_live_passes_when_all_set(self) -> None:
        settings = _make_settings(TradingMode.LIVE)
        env = _env_for(_ALL_EXCHANGES)
        validate_credentials(settings, environ=env)

    def test_live_partial_env_flags_missing(self) -> None:
        settings = _make_settings(TradingMode.LIVE)
        env = _env_for(_ALL_EXCHANGES)
        del env["BINANCE_API_SECRET"]
        with pytest.raises(MissingCredentialsError) as ei:
            validate_credentials(settings, environ=env)
        assert ei.value.missing == ["BINANCE_API_SECRET"]

    def test_testnet_mode_checks_testnet_vars(self) -> None:
        settings = _make_settings(TradingMode.TESTNET)
        env = _env_for(_ALL_EXCHANGES)  # live-style vars
        with pytest.raises(MissingCredentialsError) as ei:
            validate_credentials(settings, environ=env)
        assert "BINANCE_TESTNET_API_KEY" in ei.value.missing

    def test_empty_string_treated_as_missing(self) -> None:
        settings = _make_settings(TradingMode.LIVE)
        env = _env_for(_ALL_EXCHANGES)
        env["BINANCE_API_KEY"] = ""
        with pytest.raises(MissingCredentialsError) as ei:
            validate_credentials(settings, environ=env)
        assert "BINANCE_API_KEY" in ei.value.missing


# startup_banner


def _banner_env_masked() -> dict[str, str]:
    """Env with distinctive fake keys per exchange to verify masking."""
    return {
        Exchange("binance").name.upper() + "_API_KEY": _SAMPLE_LONG,
        Exchange("okx").name.upper() + "_API_KEY": _SAMPLE_OKX,
        Exchange("aster").name.upper() + "_API_KEY": _SAMPLE_ASTER,
        Exchange("lighter").name.upper() + "_API_KEY": _SAMPLE_LIGHTER,
    }


def _banner_testnet_env_masked() -> dict[str, str]:
    return {
        Exchange("binance").name.upper() + "_TESTNET_API_KEY": _SAMPLE_LONG,
        Exchange("okx").name.upper() + "_TESTNET_API_KEY": _SAMPLE_OKX,
        Exchange("aster").name.upper() + "_TESTNET_API_KEY": _SAMPLE_ASTER,
        Exchange("lighter").name.upper() + "_TESTNET_API_KEY": _SAMPLE_LIGHTER,
    }


class TestStartupBanner:
    def test_dry_run_banner_mentions_no_orders(self) -> None:
        banner = startup_banner(_make_settings(TradingMode.DRY_RUN), environ={})
        assert "DRY_RUN" in banner
        assert "No real orders" in banner

    def test_testnet_banner_no_real_funds(self) -> None:
        banner = startup_banner(
            _make_settings(TradingMode.TESTNET),
            environ=_banner_testnet_env_masked(),
        )
        assert "TESTNET" in banner
        assert "No real funds" in banner
        assert _SAMPLE_LONG not in banner  # fully masked except last 4
        assert "5678" in banner

    def test_live_banner_warns_real_money(self) -> None:
        banner = startup_banner(
            _make_settings(TradingMode.LIVE),
            environ=_banner_env_masked(),
        )
        assert "LIVE" in banner
        assert "REAL MONEY" in banner
        assert "5678" in banner
        assert _SAMPLE_LONG not in banner

    def test_masking_with_short_key(self) -> None:
        env = {
            Exchange("binance").name.upper() + "_API_KEY": _SAMPLE_SHORT,
            Exchange("okx").name.upper() + "_API_KEY": "",  # unset
            Exchange("aster").name.upper() + "_API_KEY": _SAMPLE_TINY,
            Exchange("lighter").name.upper() + "_API_KEY": _SAMPLE_SHORT,
        }
        banner = startup_banner(_make_settings(TradingMode.LIVE), environ=env)
        assert "<unset>" in banner
        assert "***" in banner  # 3-char key fully masked


class TestPrivateKeyVenues:
    def test_lighter_is_asked_for_what_it_actually_uses(self) -> None:
        required = required_env_vars(mode=TradingMode.LIVE, exchanges=[Exchange("lighter")])

        assert required == [
            "LIGHTER_PRIVATE_KEY",
            "LIGHTER_ACCOUNT_INDEX",
            "LIGHTER_API_KEY_INDEX",
        ]

    def test_it_is_never_asked_for_a_key_pair(self) -> None:
        required = required_env_vars(mode=TradingMode.LIVE, exchanges=[Exchange("lighter")])

        assert not any(name.endswith(("_API_KEY", "_API_SECRET")) for name in required)

    def test_the_other_two_shapes_are_untouched(self) -> None:
        """aster signs with an agent wallet, binance with a key pair."""
        assert required_env_vars(mode=TradingMode.LIVE, exchanges=[Exchange("aster")]) == [
            "ASTER_USER_ADDRESS",
            "ASTER_AGENT_ADDRESS",
            "ASTER_AGENT_PRIVATE_KEY",
        ]
        assert required_env_vars(mode=TradingMode.LIVE, exchanges=[Exchange("binance")]) == [
            "BINANCE_API_KEY",
            "BINANCE_API_SECRET",
        ]

    def test_a_venue_with_no_profile_still_gets_the_default_shape(self) -> None:
        required = required_env_vars(mode=TradingMode.LIVE, exchanges=[Exchange("madeup")])

        assert required == ["MADEUP_API_KEY", "MADEUP_API_SECRET"]
