"""Response DTOs for system_view endpoints."""

from __future__ import annotations

import dataclasses
from datetime import datetime
from typing import Any

from pydantic import Field, ValidationError

from api.api_platform.presentation.dtos import ApiResponseBase
from api.system_view.domain.views import (
    BotHeartbeatView,
    ConfigSnapshotView,
    FreshnessReport,
    GateStateView,
    HeartbeatView,
)
from shared.json_contracts import EntryScanSnapshot, RateBudgetEntry


class RateBudgetItem(ApiResponseBase):
    """One venue's request-budget reading."""

    venue: str
    used: float
    limit: float
    pct: float = Field(description="PERCENT, 0-100 - not a fraction. An alert threshold of 0.70 would never fire.")
    at: str


# The writer's field list is the key list: an additive field on RateBudgetEntry
# lands here (and trips the pin test) instead of being silently dropped by a
# hand-typed enumeration.
_ENTRY_FIELDS: tuple[str, ...] = tuple(f.name for f in dataclasses.fields(RateBudgetEntry))


def _rate_budget_items(raw: dict[str, dict[str, object]] | None) -> list[RateBudgetItem] | None:
    """The daemon's ``{venue: {...}}`` map, flattened and sorted."""
    if not raw:
        return None
    items = []
    for venue, block in sorted(raw.items()):
        try:
            payload: dict[str, Any] = {name: block[name] for name in _ENTRY_FIELDS}
            items.append(RateBudgetItem(venue=venue, **payload))
        except KeyError, ValidationError:  # pragma: no cover - malformed-block guard
            continue
    return items or None


class HeartbeatResponse(ApiResponseBase):
    """``errors_last_hour`` retains its original 1 h semantics (back-compat). ``errors_in_window``
    carries the data for whatever ``errors_window`` query param the caller asked for;
    ``errors_window`` echoes the resolved label so the UI doesn't have to assume.
    """

    ts: datetime | None
    tick: int | None
    cex: list[str]
    dex: list[str]
    age_seconds: float | None
    stale: bool
    parse_error: bool
    errors_last_hour: dict[str, dict[str, int]] | None
    errors_window: str = Field(
        default="1h",
        description="Echoes the requested window - one of '1h' / '4h' / '24h' / '7d'.",
    )
    errors_in_window: dict[str, dict[str, int]] | None = Field(
        default=None,
        description=(
            "Per-source error counts over the requested window. Null when the "
            "daemon hasn't been upgraded with multi-window snapshots and the "
            "requested window is wider than 1 h."
        ),
    )
    rate_budget: list[RateBudgetItem] | None = Field(
        default=None,
        description=(
            "Each metered venue's own request counter as the daemon received it. binance and aster meter market data and ORDER PLACEMENT in one per-IP bucket, so this is how close collection is to starving the bot. Null from a daemon predating the field; a venue that reports nothing (bybit, okx, every native DEX) is absent rather than zero, because zero would read as 'budget free'."
        ),
    )
    phase: str | None = Field(
        default=None,
        description=(
            "The collection phase running right now ('funding', 'prices', 'liquidity', 'latest_prices') or 'idle'. `tick` counts COMPLETED ticks, so it cannot separate a phase still running from a wedged loop - the hourly price+liquidity phase froze it for 17 minutes and read as a wedge every hour. Null from a daemon predating the field."
        ),
    )
    phase_elapsed_seconds: float | None = Field(
        default=None,
        description=(
            "How long the current phase has been running, computed by the API "
            "server from the phase's start stamp. Null while idle. This is the "
            "number a phase-stuck alert should read; heartbeat age answers the "
            "different question of whether the process is alive at all."
        ),
    )
    phase_overruns: int | None = Field(
        default=None,
        description=(
            "Phases that outran their budget since daemon start. Counted, "
            "never cancelled: aborting an hourly collection to sharpen a "
            "metric would lose the cycle's data."
        ),
    )
    last_overrun_phase: str | None = Field(default=None)
    last_overrun_ts: datetime | None = Field(default=None)

    @classmethod
    def from_view(cls, v: HeartbeatView, *, errors_window: str = "1h") -> HeartbeatResponse:
        # Resolve the per-window block. The daemon writes a redundant ``1h``
        # entry in ``errors_by_window``; if absent (older daemon) we fall back
        # to ``errors_last_hour`` so the dashboard still has data.
        in_window: dict[str, dict[str, int]] | None = None
        if (
            v.errors_by_window is not None and errors_window in v.errors_by_window
        ):  # pragma: no cover - normal path covered; back-compat branch tested
            in_window = v.errors_by_window[errors_window]
        elif errors_window == "1h":  # pragma: no cover - older-daemon back-compat path
            in_window = v.errors_last_hour
        return cls(
            ts=v.ts,
            tick=v.tick,
            cex=list(v.cex),
            dex=list(v.dex),
            age_seconds=v.age_seconds,
            stale=v.stale,
            parse_error=v.parse_error,
            errors_last_hour=v.errors_last_hour,
            errors_window=errors_window,
            errors_in_window=in_window,
            rate_budget=_rate_budget_items(v.rate_budget),
            phase=v.phase,
            phase_elapsed_seconds=v.phase_elapsed_seconds,
            phase_overruns=v.phase_overruns,
            last_overrun_phase=v.last_overrun_phase,
            last_overrun_ts=v.last_overrun_ts,
        )


class FreshnessItem(ApiResponseBase):
    source: str
    path: str
    age_seconds: float | None
    threshold_seconds: int
    status: str

    @classmethod
    def from_report(cls, r: FreshnessReport) -> FreshnessItem:
        return cls(
            source=r.source,
            path=r.path,
            age_seconds=r.age_seconds,
            threshold_seconds=r.threshold_seconds,
            status=r.status,
        )


class FreshnessResponse(ApiResponseBase):
    items: list[FreshnessItem]


class ConfigSnapshotResponse(ApiResponseBase):
    available: bool
    knobs: dict[str, object]

    @classmethod
    def from_view(cls, v: ConfigSnapshotView) -> ConfigSnapshotResponse:
        return cls(available=v.available, knobs=v.knobs)


class GateStateResponse(ApiResponseBase):
    available: bool
    stale: bool
    kill_switch: dict[str, object] | None = Field(
        description=(
            "PER-VENUE entry blocker, NOT a global stop: only pairs with a "
            "leg on a blocked venue are refused; the bot keeps trading "
            "elsewhere. `active` = at least one block exists; `reason` = "
            "first block (legacy), `reasons` = ALL of them; `since` = when "
            "the switch flipped to its current state (carried across bot "
            "restarts from the last snapshot)."
        )
    )
    halt_switch: dict[str, object] | None = Field(
        description="Operator halt of the whole bot loop. `since` as in kill_switch."
    )
    pre_liq: dict[str, object] | None = Field(
        description=(
            "ENTRY gate: account margin utilization (used_margin / total_equity per venue), not distance to liquidation. `current_max_margin_ratio` over `threshold` blocks NEW entries on that venue (`unsafe_exchanges` lists them). The pre-liquidation EXIT is a separate bot mechanism not shown here."
        )
    )

    @classmethod
    def from_view(cls, v: GateStateView) -> GateStateResponse:
        return cls(
            available=v.available,
            stale=v.stale,
            kill_switch=v.kill_switch,
            halt_switch=v.halt_switch,
            pre_liq=v.pre_liq,
        )


class EntryCandidateItem(ApiResponseBase):
    symbol: str
    long_exchange: str
    short_exchange: str
    score: float
    expected_net_usd: float
    outcome: str = Field(description="`opened`, or the rule that stopped the candidate.")
    venues: list[str] = Field(description="Venues the rule is about; empty when it is about the pair.")


class EntryScanResponse(ApiResponseBase):
    """The engine's last scan for new entries, and what stopped them."""

    available: bool
    ts: datetime | None = None
    coins: int = 0
    venue_pairs: int = 0
    dropped: dict[str, int] = Field(default_factory=dict)
    candidates: list[EntryCandidateItem] = Field(default_factory=list)
    holding: int = 0
    max_positions: int = 0
    min_score: float | None = None
    min_history_hours: float | None = None
    min_spread_8h: float | None = Field(default=None, description="Fraction per 8 hours.")
    max_spread_8h: float | None = Field(default=None, description="Fraction per 8 hours; null when not capped.")

    @classmethod
    def from_snapshot(cls, scan: EntryScanSnapshot | None) -> EntryScanResponse:
        if scan is None:
            return cls(available=False)
        return cls.model_validate({"available": True, **dataclasses.asdict(scan)})


class BotHealthResponse(ApiResponseBase):
    """``available=False`` (with ``state='unknown'``) when the bot hasn't written a heartbeat yet - the
    UI renders "no heartbeat" instead of erroring. ``age_seconds`` / ``stale`` are server-computed
    against ``stale_threshold_seconds``.
    """

    available: bool
    ts: datetime | None = Field(default=None, description="Last heartbeat time, ISO-8601 UTC; null if unavailable.")
    age_seconds: float | None = Field(default=None, description="now - ts, server-computed; null if ts is null.")
    stale: bool
    stale_threshold_seconds: int = Field(description="Age above which the heartbeat counts as stale.")
    state: str = Field(description="running | starting | halted | stopped | error | unknown.")
    detail: str | None = Field(default=None, description="Reason string for halted/error/stopped; else null.")
    version: str | None = None
    uptime_seconds: int | None = None
    loop_tick: int | None = None
    phase_timeouts: int | None = Field(
        default=None,
        description=(
            "Tick phases (scan/open/...) that hit their timeout budget since process start. Bot-side watchdog trips - invisible to the daemon's per-venue error counters. Null for an older bot."
        ),
    )
    last_phase_timeout_ts: datetime | None = Field(
        default=None, description="When the most recent phase timeout happened; null if none."
    )
    last_phase_timeout_phase: str | None = Field(
        default=None, description="Which phase timed out most recently (e.g. 'scan'); null if none."
    )

    @classmethod
    def from_view(cls, v: BotHeartbeatView) -> BotHealthResponse:
        return cls(
            available=v.available,
            ts=v.ts,
            age_seconds=v.age_seconds,
            stale=v.stale,
            stale_threshold_seconds=v.stale_threshold_seconds,
            state=v.state,
            detail=v.detail,
            version=v.version,
            uptime_seconds=v.uptime_seconds,
            loop_tick=v.loop_tick,
            phase_timeouts=v.phase_timeouts,
            last_phase_timeout_ts=v.last_phase_timeout_ts,
            last_phase_timeout_phase=v.last_phase_timeout_phase,
        )
