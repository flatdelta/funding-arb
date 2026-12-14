"""`examples/.env.live.example` must have a slot for every variable a live engine reads."""

from __future__ import annotations

from pathlib import Path

import pytest
from dotenv import dotenv_values

from bot.application.trading_mode import TradingMode
from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.config.validator import required_env_vars
from bot.infrastructure.exchanges.profiles import all_profiles


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / ".env.live.example"

# Read by Compose or by a gateway builder and not by the credential gate, so
# the gate cannot name them: the wiring `deployment/docker-compose.yml`
# interpolates, the database, the halt file, and what the edgeX and Lighter
# gateways take straight from the environment.
READ_OUTSIDE_THE_GATE = (
    "BOT_ENV_FILE",
    "CONFIG_FILE",
    "LOG_DIR",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "DATABASE_URL",
    "FUNDING_ARB_HALT_FILE",
    "EDGEX_ACCOUNT_ID",
    "EDGEX_API_PASSPHRASE",
    "EDGEX_TRADING_PRIVATE_KEY",
    "LIGHTER_SIGNER_LIBRARY_PATH",
)


def _slots() -> dict[str, str | None]:
    """What the example assigns."""
    return dotenv_values(EXAMPLE)


def _live_venues() -> list[str]:
    """Venues with a live order gateway: through ccxt, or a native one of their own."""
    return sorted(
        name
        for name, profile in all_profiles().items()
        if profile.supports_live_ccxt or "build_real_gateway" in vars(type(profile))
    )


def _gate_names(venue: str) -> list[str]:
    return required_env_vars(mode=TradingMode.LIVE, exchanges=[Exchange(venue)])


def test_live_venues_are_derived_from_both_kinds_of_gateway() -> None:
    """An empty or halved list would let every check below pass on nothing."""
    venues = _live_venues()

    assert "binance" in venues  # ccxt gateway
    assert "hyperliquid" in venues  # native gateway, `supports_live_ccxt` is False
    assert "htx" not in venues  # market data and dry-run only


@pytest.mark.parametrize("venue", _live_venues())
def test_example_has_a_slot_for_everything_the_credential_gate_asks_for(venue: str) -> None:
    slots = _slots()

    missing = [name for name in _gate_names(venue) if name not in slots]

    assert not missing, f"{EXAMPLE.name} has no slot for {missing}"


@pytest.mark.parametrize("name", READ_OUTSIDE_THE_GATE)
def test_example_has_a_slot_for_what_is_read_outside_the_gate(name: str) -> None:
    assert name in _slots(), f"{EXAMPLE.name} has no slot for {name}"


def test_credential_slots_are_empty() -> None:
    """A filled-in copy must never be the one that gets committed."""
    slots = _slots()

    filled = [name for venue in _live_venues() for name in _gate_names(venue) if slots.get(name)]

    assert not filled, f"{EXAMPLE.name} carries a value in {filled}"


def test_state_database_is_postgres() -> None:
    """SQLite was retired; the engine's only backend is Postgres over psycopg."""
    assert (_slots()["DATABASE_URL"] or "").startswith("postgresql+psycopg://")
