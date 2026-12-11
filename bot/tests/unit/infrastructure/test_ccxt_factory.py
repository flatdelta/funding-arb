"""Tests for ccxt_factory: credential loading, testnet config, unsupported exchanges."""

from __future__ import annotations

import pytest

from bot.application.trading_mode import TradingMode
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.ccxt_factory import (
    UnsupportedExchangeError,
    build_ccxt_client,
    credentials_for,
)


_FAKE_KEY = "fake-key"  # pragma: allowlist secret
_FAKE_SECRET = "fake-secret"  # pragma: allowlist secret
_FAKE_PASS = "fake-passphrase"  # pragma: allowlist secret


def _env_for(ex: str, *, testnet: bool = False, with_pass: bool = False) -> dict[str, str]:
    suffix = "_TESTNET" if testnet else ""
    prefix = ex.upper() + suffix
    env = {prefix + "_API_KEY": _FAKE_KEY, prefix + "_API_SECRET": _FAKE_SECRET}
    if with_pass:
        env[prefix + "_API_PASSPHRASE"] = _FAKE_PASS
    return env


# credentials_for


class TestCredentialsFor:
    def test_dry_run_returns_empty(self) -> None:
        assert credentials_for(Exchange("binance"), TradingMode.DRY_RUN, environ={}) == {}

    def test_live_reads_key_and_secret(self) -> None:
        creds = credentials_for(
            Exchange("binance"),
            TradingMode.LIVE,
            environ=_env_for("binance"),
        )
        assert creds == {"apiKey": _FAKE_KEY, "secret": _FAKE_SECRET}

    def test_live_okx_includes_passphrase(self) -> None:
        creds = credentials_for(
            Exchange("okx"),
            TradingMode.LIVE,
            environ=_env_for("okx", with_pass=True),
        )
        assert creds["apiKey"] == _FAKE_KEY
        assert creds["secret"] == _FAKE_SECRET
        assert creds["password"] == _FAKE_PASS  # CCXT uses "password" for OKX passphrase

    def test_testnet_uses_testnet_env_vars(self) -> None:
        # Live vars present but testnet mode -> testnet vars looked up, not
        # found
        env = _env_for("binance", testnet=False)  # live vars
        creds = credentials_for(Exchange("binance"), TradingMode.TESTNET, environ=env)
        # Live vars ignored; testnet vars absent -> empty strings
        assert creds == {"apiKey": "", "secret": ""}

    def test_testnet_picks_up_testnet_vars(self) -> None:
        env = _env_for("binance", testnet=True)
        creds = credentials_for(Exchange("binance"), TradingMode.TESTNET, environ=env)
        assert creds["apiKey"] == _FAKE_KEY
        assert creds["secret"] == _FAKE_SECRET

    def test_missing_vars_return_empty_strings(self) -> None:
        """Missing env vars do not raise - validator is a separate concern."""
        creds = credentials_for(Exchange("binance"), TradingMode.LIVE, environ={})
        assert creds == {"apiKey": "", "secret": ""}


# build_ccxt_client


class TestBuildCcxtClient:
    def test_dry_run_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="dry-run"):
            build_ccxt_client(Exchange("binance"), TradingMode.DRY_RUN, environ={})

    def test_lighter_live_builds_with_signer_config(self) -> None:
        env = {
            "LIGHTER_PRIVATE_KEY": "0xfake",  # pragma: allowlist secret
            "LIGHTER_CHAIN_ID": "304",
            "LIGHTER_ACCOUNT_INDEX": "7",
            "LIGHTER_API_KEY_INDEX": "4",
            "LIGHTER_SIGNER_LIBRARY_PATH": "/opt/lighter/signer.so",
        }
        client = build_ccxt_client(Exchange("lighter"), TradingMode.LIVE, environ=env)
        assert client.privateKey == "0x" + "00" * 32  # dummy presence flag
        assert client.options["auths"]["7"]["4"]["lighterPrivateKey"] == "0xfake"  # pragma: allowlist secret
        # Lighter doesn't use apiKey/secret - those should be cleared.
        assert client.apiKey in (None, "")
        # Lighter-specific options round-tripped through CCXT.
        assert client.options["chainId"] == 304
        assert client.options["accountIndex"] == 7
        assert client.options["apiKeyIndex"] == 4
        assert client.options["libraryPath"] == "/opt/lighter/signer.so"
        assert client.options["builderFee"] is False

    def test_lighter_testnet_reads_testnet_prefix(self) -> None:
        env = {
            "LIGHTER_TESTNET_PRIVATE_KEY": "0xtestnetkey",  # pragma: allowlist secret
            "LIGHTER_TESTNET_ACCOUNT_INDEX": "1",
            "LIGHTER_TESTNET_API_KEY_INDEX": "0",
            "LIGHTER_TESTNET_SIGNER_LIBRARY_PATH": "/opt/lighter/signer-testnet.so",
        }
        client = build_ccxt_client(Exchange("lighter"), TradingMode.TESTNET, environ=env)
        # UI key rides nested; top-level privateKey is the presence dummy.
        assert client.options["auths"]["1"]["0"]["lighterPrivateKey"] == "0xtestnetkey"  # pragma: allowlist secret
        assert client.privateKey == "0x" + "00" * 32
        # CCXT's `set_sandbox_mode` forces `options['chainId'] = 300` for
        # Lighter testnet (the testnet chain id is protocol-fixed).
        assert client.options["chainId"] == 300
        assert client.options["accountIndex"] == 1

    def test_unknown_exchange_unsupported(self) -> None:
        with pytest.raises(UnsupportedExchangeError, match="unknown"):
            build_ccxt_client(Exchange("unknown"), TradingMode.LIVE, environ={})

    def test_binance_live_builds_successfully(self) -> None:
        client = build_ccxt_client(
            Exchange("binance"),
            TradingMode.LIVE,
            environ=_env_for("binance"),
        )
        # CCXT's binanceusdm class
        assert client.__class__.__name__.lower().startswith("binance")
        # Sandbox mode not on
        assert getattr(client, "urls", {}).get("api") is not None
        # apiKey populated
        assert client.apiKey == _FAKE_KEY

    def test_binance_testnet_routes_to_demo(self) -> None:
        # Binance deprecated the standalone futures testnet in mid-2025 and
        # migrated users to the unified demo.binance.com environment.
        client = build_ccxt_client(
            Exchange("binance"),
            TradingMode.TESTNET,
            environ=_env_for("binance", testnet=True),
        )
        api = client.urls.get("api")
        flat = " ".join(str(v) for v in api.values()) if isinstance(api, dict) else str(api)
        assert "demo" in flat.lower(), f"Expected demo-* URLs after enable_demo_trading, got: {flat}"

    def test_okx_live_builds_with_passphrase(self) -> None:
        client = build_ccxt_client(
            Exchange("okx"),
            TradingMode.LIVE,
            environ=_env_for("okx", with_pass=True),
        )
        assert client.password == _FAKE_PASS

    def test_aster_testnet_overrides_urls(self) -> None:
        # If aster is installed in ccxt; otherwise raises UnsupportedExchangeError
        try:
            client = build_ccxt_client(
                Exchange("aster"),
                TradingMode.TESTNET,
                environ=_env_for("aster", testnet=True),
            )
        except UnsupportedExchangeError as e:
            pytest.skip(f"aster not in installed ccxt: {e}")

        api = client.urls.get("api")
        flat = " ".join(str(v) for v in api.values()) if isinstance(api, dict) else str(api)
        assert "testnet" in flat.lower()
