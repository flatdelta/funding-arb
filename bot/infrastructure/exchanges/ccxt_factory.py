"""CCXT client factory for live / testnet trading."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import ccxt.async_support as ccxt_async

from bot.application.trading_mode import TradingMode
from bot.domain.value_objects.symbol import Exchange
from shared.ccxt_attribution import apply_attribution_switch


if TYPE_CHECKING:
    from bot.infrastructure.exchanges.profile import ExchangeProfile


class UnsupportedExchangeError(RuntimeError):
    """Raised when trading is requested for an exchange the factory doesn't support (neither live nor
    testnet). Examples: 'hyperliquid' (no CCXT live path), any unknown name.
    """


def credentials_for(
    exchange: Exchange,
    mode: TradingMode,
    *,
    environ: dict[str, str] | None = None,
    purpose: str = "trading",
) -> dict[str, str]:
    """Read API credentials from env based on exchange + mode."""
    if mode is TradingMode.DRY_RUN:
        # Dry-run doesn't need any credentials - gateway simulates fills
        return {}

    # Local import avoids a hard import cycle: profiles/__init__.py imports
    # UnsupportedExchangeError from this module.
    from bot.infrastructure.exchanges.profiles import try_profile_for

    env = environ if environ is not None else os.environ
    prefix = exchange.name.upper()
    # Empty unless the caller is the treasury and an override exists, so every
    # venue whose accounts already match keeps today's behaviour.
    treasury_prefix = "_TREASURY" if purpose == "treasury" and env.get(f"{prefix}_TREASURY_API_KEY") else ""
    suffix = "_TESTNET" if mode is TradingMode.TESTNET else ""

    creds: dict[str, str] = {
        "apiKey": env.get(f"{prefix}{treasury_prefix}{suffix}_API_KEY", "")
        or env.get(f"{prefix}{suffix}_API_KEY", ""),
        "secret": env.get(f"{prefix}{treasury_prefix}{suffix}_API_SECRET", "")
        or env.get(f"{prefix}{suffix}_API_SECRET", ""),
    }

    profile = try_profile_for(exchange)
    if profile is not None and profile.requires_passphrase:
        creds["password"] = env.get(f"{prefix}{treasury_prefix}{suffix}_API_PASSPHRASE", "") or env.get(
            f"{prefix}{suffix}_API_PASSPHRASE", ""
        )

    return creds


def build_ccxt_client(
    exchange: Exchange,
    mode: TradingMode,
    *,
    environ: dict[str, str] | None = None,
    purpose: str = "trading",
) -> Any:
    """Construct an authenticated, sandbox-aware CCXT async client."""
    if mode is TradingMode.DRY_RUN:
        raise ValueError(
            "build_ccxt_client called with dry-run mode; use DryRunGateway instead. Factory is for live/testnet only."
        )

    # Local import to keep the cycle clean (profiles/__init__.py imports
    # UnsupportedExchangeError defined above).
    from bot.infrastructure.exchanges.profiles import try_profile_for

    profile = try_profile_for(exchange)
    if profile is None:
        raise UnsupportedExchangeError(
            f"unknown exchange {exchange.name!r}. Register an ExchangeProfile in bot.infrastructure.exchanges.profiles."
        )

    if (
        purpose == "trading" and not profile.supports_live_ccxt
    ):  # pragma: no cover - guard for native-only venues; hyperliquid-side
        raise UnsupportedExchangeError(
            f"{exchange.name!r} does not support live trading via CCXT. Live trading requires a custom adapter."
        )

    if profile.ccxt_class_id is None:  # pragma: no cover - belt-and-braces consistency guard
        raise UnsupportedExchangeError(f"{exchange.name!r} has no ccxt_class_id; cannot build CCXT client.")

    creds = credentials_for(exchange, mode, environ=environ, purpose=purpose)
    config: dict[str, Any] = {
        "enableRateLimit": True,
        "options": {
            "adjustForTimeDifference": True,
            "defaultType": profile.default_exchange_type(),
        },
        **creds,
    }
    # Hook for venues with non-standard auth. Defaults to no-op on
    # `BaseExchangeBehaviour`; LighterProfile overrides to inject privateKey +
    # chainId + accountIndex + apiKeyIndex + libraryPath and remove the unused
    # apiKey/secret pair.
    env = environ if environ is not None else os.environ
    config = profile.merge_ccxt_config(config, env, mode)

    client_class = getattr(ccxt_async, profile.ccxt_class_id, None)
    if client_class is None:  # pragma: no cover - guard for ccxt-renaming/removal
        raise UnsupportedExchangeError(
            f"CCXT has no class named {profile.ccxt_class_id!r} for exchange {exchange.name!r}."
        )

    client = client_class(config)
    apply_attribution_switch(client, env)
    if mode is TradingMode.TESTNET:
        _configure_testnet(profile, client)
    return client


def _configure_testnet(profile: ExchangeProfile, client: Any) -> None:
    """Delegate testnet bring-up to the profile."""
    profile.configure_for_testnet(client)
