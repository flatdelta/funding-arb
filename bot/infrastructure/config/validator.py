"""Credential validator - fail-fast startup check."""

from __future__ import annotations

import os
from collections.abc import Iterable

from bot.application.settings import AppSettings
from bot.application.trading_mode import TradingMode
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.exchanges.profiles import try_profile_for


class MissingCredentialsError(RuntimeError):
    """Raised at startup when trading_mode requires credentials that aren't set."""

    def __init__(self, *, mode: TradingMode, missing: list[str]) -> None:
        self.mode = mode
        self.missing = missing
        super().__init__(f"trading_mode={mode.value!r} requires credentials not present in env: {missing}")


def required_env_vars(
    *,
    mode: TradingMode,
    exchanges: Iterable[Exchange],
) -> list[str]:
    """Compute the list of env var names that must be set for this mode. DRY_RUN returns an empty list."""
    if mode is TradingMode.DRY_RUN:
        return []

    suffix = mode.credential_suffix  # "_TESTNET" or ""
    required: list[str] = []
    for ex in exchanges:
        prefix = ex.name.upper()
        profile = try_profile_for(ex)
        if profile is not None and profile.requires_user_address:
            required.append(f"{prefix}{suffix}_USER_ADDRESS")
            required.append(f"{prefix}{suffix}_AGENT_ADDRESS")
            required.append(f"{prefix}{suffix}_AGENT_PRIVATE_KEY")
        elif profile is not None and getattr(profile, "requires_private_key", False):
            required.append(f"{prefix}{suffix}_PRIVATE_KEY")
            required.append(f"{prefix}{suffix}_ACCOUNT_INDEX")
            required.append(f"{prefix}{suffix}_API_KEY_INDEX")
        else:
            required.append(f"{prefix}{suffix}_API_KEY")
            required.append(f"{prefix}{suffix}_API_SECRET")
        if profile is not None and profile.requires_passphrase:
            required.append(f"{prefix}{suffix}_API_PASSPHRASE")
    return required


def validate_credentials(
    settings: AppSettings,
    *,
    environ: dict[str, str] | None = None,
) -> None:
    """Crash with MissingCredentialsError if any required env var is unset."""
    env = environ if environ is not None else dict(os.environ)

    all_exchanges = list(settings.trading_dex) + list(settings.trading_cex)
    required = required_env_vars(mode=settings.trading_mode, exchanges=all_exchanges)

    missing = [key for key in required if not env.get(key)]
    if missing:
        raise MissingCredentialsError(mode=settings.trading_mode, missing=missing)


def startup_banner(settings: AppSettings, *, environ: dict[str, str] | None = None) -> str:
    """A one-line (well, a few) human-readable banner to log at startup. Shows trading_mode, DB URL,
    and masked credentials for each exchange.
    """
    env = environ if environ is not None else dict(os.environ)
    mode = settings.trading_mode

    lines = [
        "-" * 60,
        f"  TRADING MODE: {mode.value.upper()}",
    ]

    if mode is TradingMode.DRY_RUN:
        lines.append("  No real orders will be placed.")
    elif mode is TradingMode.TESTNET:
        lines.append("  Testnet endpoints. No real funds at risk.")
    else:  # LIVE
        lines.append("  REAL MONEY AT RISK.")

    lines.append(f"  DB: {settings.state_db_url}")

    if mode is not TradingMode.DRY_RUN:
        suffix = mode.credential_suffix
        for ex in list(settings.trading_dex) + list(settings.trading_cex):
            key_env = f"{ex.name.upper()}{suffix}_API_KEY"
            key_val = env.get(key_env, "")
            masked = _mask(key_val)
            lines.append(f"  {ex.name}: key={masked}")

    lines.append("-" * 60)
    return "\n".join(lines)


def _mask(value: str) -> str:
    """Show last 4 chars, mask the rest."""
    if not value:
        return "<unset>"
    if len(value) <= 4:
        return "*" * len(value)
    return "*" * (len(value) - 4) + value[-4:]
