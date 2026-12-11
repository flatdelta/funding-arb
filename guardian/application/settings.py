"""GuardianSettings - plain dataclass config loaded from config_guardian.json."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import cast


@dataclass(frozen=True)
class GuardianSettings:
    mode: str = "live"
    # Venues to read every poll. The bot's own config is merged in at startup
    # (``bot_config_path``) so a venue added to the bot is never silently
    # unguarded; a venue REMOVED from the bot stays here until its positions
    # are gone, which is why this list exists at all.
    venues: tuple[str, ...] = ()
    bot_config_path: str | None = "config.json"
    poll_interval_sec: int = 60
    venue_timeout_sec: float = 20.0
    qty_rel_tolerance: Decimal = Decimal("0.02")
    abs_usd_tolerance: Decimal = Decimal("5")
    # Polls in a row before a finding is CONFIRMED (Telegram error level).
    escalate_after_polls: int = 3
    # Polls in a row before an exposure finding halts entries (1 = at once).
    halt_after_polls: int = 1
    # Polls in a row of blindness (a venue or the DB unreadable) before entries
    # halt - an unguarded bot is the plan's "guardian failure".
    blind_halt_after_polls: int = 5
    # Repeat a still-open finding every N polls after confirmation (0 = never).
    remind_every_polls: int = 30
    churn_window_min: int = 60
    churn_threshold: int = 3
    halt_file_path: str = "data_ccxt/halt_live"
    flatten_enabled: bool = False
    flatten_after_polls: int = 3
    flatten_max_notional_usd: Decimal = Decimal("1500")
    flatten_cooldown_sec: int = 300
    flatten_max_actions_per_symbol_per_hour: int = 2
    extra: dict[str, object] = field(default_factory=dict, compare=False)

    _KNOWN = (
        "mode",
        "venues",
        "bot_config_path",
        "poll_interval_sec",
        "venue_timeout_sec",
        "qty_rel_tolerance",
        "abs_usd_tolerance",
        "escalate_after_polls",
        "halt_after_polls",
        "blind_halt_after_polls",
        "remind_every_polls",
        "churn_window_min",
        "churn_threshold",
        "halt_file_path",
        "flatten_enabled",
        "flatten_after_polls",
        "flatten_max_notional_usd",
        "flatten_cooldown_sec",
        "flatten_max_actions_per_symbol_per_hour",
    )
    _DECIMALS = ("qty_rel_tolerance", "abs_usd_tolerance", "flatten_max_notional_usd")

    def __post_init__(self) -> None:
        for name in ("escalate_after_polls", "halt_after_polls", "blind_halt_after_polls", "flatten_after_polls"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1")
        if self.churn_threshold < 1:
            raise ValueError("churn_threshold must be >= 1")
        if self.poll_interval_sec < 1:
            raise ValueError("poll_interval_sec must be >= 1")

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> GuardianSettings:
        data: dict[str, object] = {k: v for k, v in raw.items() if k in cls._KNOWN}
        if "venues" in data:
            data["venues"] = tuple(str(v) for v in cast("Iterable[object]", data["venues"]))
        for key in cls._DECIMALS:
            if key in data:
                data[key] = Decimal(str(data[key]))
        return cls(**data)  # type: ignore[arg-type]

    @classmethod
    def from_json(cls, path: str | Path) -> GuardianSettings:
        return cls.from_dict(json.loads(Path(path).read_text()))

    def with_bot_venues(self, bot_config: dict[str, object]) -> GuardianSettings:
        """Union our venue list with the bot's ``trading_dex`` + ``trading_cex``."""
        bot_venues = [
            str(v) for key in ("trading_dex", "trading_cex") for v in cast("Iterable[object]", bot_config.get(key, ()))
        ]
        merged = list(self.venues)
        merged.extend(v for v in bot_venues if v not in merged)
        return replace(self, venues=tuple(merged))
