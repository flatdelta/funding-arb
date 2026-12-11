"""Read ``data_ccxt/bot_heartbeat_<mode>.json`` (contract owned by bot/)."""

from __future__ import annotations

from datetime import UTC, datetime

import orjson

from api.system_view.domain.views import BotHeartbeatView
from api.system_view.infrastructure.path_registry import BotHeartbeatPathRegistry
from shared.json_contracts import bot_heartbeat_from_payload


# Beyond this age (sec) a live-claiming heartbeat is treated as lost. Default
# is ~3x the bot's 30 s write cadence (tolerates two missed writes), floored at
# 60 s.
DEFAULT_STALE_THRESHOLD_SECONDS = 90

# States that assert the process is alive; if the heartbeat goes stale while
# claiming one of these, the bot has died without saying so -> "unknown".
_LIVE_CLAIM_STATES = frozenset({"running", "starting", "halted", "error"})

_UNKNOWN = "unknown"


class BotHeartbeatReader:
    def __init__(
        self,
        registry: BotHeartbeatPathRegistry,
        stale_threshold_seconds: int = DEFAULT_STALE_THRESHOLD_SECONDS,
    ) -> None:
        self._registry = registry
        self._stale_threshold = stale_threshold_seconds

    def read(self, mode: str, now: datetime | None = None) -> BotHeartbeatView:
        anchor = now if now is not None else datetime.now(UTC)
        path = self._registry.path_for(mode)

        if not path.exists():
            return self._unavailable()
        try:
            raw = orjson.loads(path.read_bytes())
        except ValueError, OSError:
            return self._unavailable()

        snapshot = bot_heartbeat_from_payload(raw)
        if snapshot is None:
            return self._unavailable()

        try:
            ts = datetime.fromisoformat(snapshot.ts)
        except ValueError:
            return self._unavailable()

        age = (anchor - ts).total_seconds()
        stale = age > self._stale_threshold
        state = self._resolve_state(snapshot.state, stale=stale)
        return BotHeartbeatView(
            available=True,
            ts=ts,
            age_seconds=age,
            stale=stale,
            stale_threshold_seconds=self._stale_threshold,
            state=state,
            detail=snapshot.detail,
            version=snapshot.version,
            uptime_seconds=snapshot.uptime_seconds,
            loop_tick=snapshot.loop_tick,
            phase_timeouts=snapshot.phase_timeouts,
            last_phase_timeout_ts=_parse_ts_or_none(snapshot.last_phase_timeout_ts),
            last_phase_timeout_phase=snapshot.last_phase_timeout_phase,
        )

    def _resolve_state(self, written: str, *, stale: bool) -> str:
        """Server-derived final state (the UI does not recompute)."""
        if written not in _LIVE_CLAIM_STATES and written != "stopped":
            return _UNKNOWN
        if stale and written in _LIVE_CLAIM_STATES:
            return _UNKNOWN
        return written

    def _unavailable(self) -> BotHeartbeatView:
        return BotHeartbeatView(
            available=False,
            ts=None,
            age_seconds=None,
            stale=True,
            stale_threshold_seconds=self._stale_threshold,
            state=_UNKNOWN,
            detail=None,
            version=None,
            uptime_seconds=None,
            loop_tick=None,
        )


def _parse_ts_or_none(raw: str | None) -> datetime | None:
    """Optional telemetry timestamp - malformed must not fail the view."""
    if raw is None:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None
