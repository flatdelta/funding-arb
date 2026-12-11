"""Per-venue price cap for IOC entry legs."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Protocol

from bot.application.settings import AppSettings
from bot.domain.value_objects.symbol import Exchange


class _HasHalfSpread(Protocol):
    half_spread_bps: Decimal


def resolve_entry_price_caps(
    settings: AppSettings,
    profiles: Mapping[str, _HasHalfSpread],
) -> dict[Exchange, Decimal] | None:
    """Per-venue cap in bps, or ``None`` when the feature is disabled."""
    if not settings.entry_price_cap_enabled:
        return None
    overrides = {name.lower(): bps for name, bps in settings.entry_price_cap_bps.items()}
    caps: dict[Exchange, Decimal] = {}
    for name, profile in profiles.items():
        derived = max(
            settings.entry_price_cap_half_spread_multiple * profile.half_spread_bps,
            settings.entry_price_cap_min_bps,
        )
        caps[Exchange(name)] = overrides.get(name.lower(), derived)
    return caps
