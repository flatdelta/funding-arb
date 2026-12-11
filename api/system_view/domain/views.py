"""Read-DTOs for system_view (domain layer - no infra deps)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class HeartbeatView:
    """Daemon heartbeat as exposed by the API."""

    ts: datetime | None
    tick: int | None
    cex: tuple[str, ...]
    dex: tuple[str, ...]
    age_seconds: float | None
    stale: bool
    parse_error: bool
    errors_last_hour: dict[str, dict[str, int]] | None
    errors_by_window: dict[str, dict[str, dict[str, int]]] | None = None
    # ``{venue: {used, limit, pct, at}}``, the venue's own counter as the
    # daemon received it.
    rate_budget: dict[str, dict[str, object]] | None = None
    # ``tick`` counts COMPLETED ticks, so a phase still running is
    # indistinguishable from a wedged loop by that number alone - the hourly
    # price+liquidity phase held it still for 17 minutes and tripped the wedge
    # alert every hour for two days. ``phase`` says what is running,
    # ``phase_elapsed_seconds`` for how long.
    phase: str | None = None
    phase_elapsed_seconds: float | None = None
    phase_overruns: int | None = None
    last_overrun_phase: str | None = None
    last_overrun_ts: datetime | None = None


@dataclass(frozen=True, slots=True)
class FreshnessReport:
    """One per data source (e.g. funding/liquidity/prices)."""

    source: str
    path: str
    age_seconds: float | None
    threshold_seconds: int
    status: str  # "ok" | "degraded" | "missing"


@dataclass(frozen=True, slots=True)
class ConfigSnapshotView:
    """Whitelisted subset of config.live.json."""

    knobs: dict[str, object]
    available: bool


@dataclass(frozen=True, slots=True)
class GateStateView:
    """Aggregated bot gate state (kill-switch, halt-switch, pre-liq margin)."""

    available: bool
    stale: bool
    kill_switch: dict[str, object] | None
    halt_switch: dict[str, object] | None
    pre_liq: dict[str, object] | None


@dataclass(frozen=True, slots=True)
class BotHeartbeatView:
    """Per-mode bot liveness as exposed by the API."""

    available: bool
    ts: datetime | None
    age_seconds: float | None
    stale: bool
    stale_threshold_seconds: int
    state: str
    detail: str | None
    version: str | None
    uptime_seconds: int | None
    loop_tick: int | None
    # Tick-phase watchdog trips (scan/open/... hit their timeout budget) since
    # process start - the bot-side failure class that daemon error counters
    # can't see. None for a bot that predates the field.
    phase_timeouts: int | None = None
    last_phase_timeout_ts: datetime | None = None
    last_phase_timeout_phase: str | None = None
