"""Read ``data_ccxt/daemon_heartbeat.json`` written by data_daemon's JsonHeartbeatWriter."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import orjson

from api.system_view.domain.views import HeartbeatView
from shared.json_contracts import heartbeat_from_payload


# Beyond this age (sec) the heartbeat is flagged ``stale=true`` regardless of
# what the daemon reports. Mirrors the standalone healthcheck CLI default.
DEFAULT_STALE_THRESHOLD_SECONDS = 180


def _parse_ts(raw: str | None) -> datetime | None:
    """ISO-8601 or nothing - a malformed stamp is absent, not now()."""
    if raw is None:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _elapsed_since(raw: str | None, anchor: datetime) -> float | None:
    """Seconds the running phase has been running, or None while idle."""
    started = _parse_ts(raw)
    if started is None:
        return None
    return (anchor - started).total_seconds()


class HeartbeatReader:
    def __init__(self, path: Path, stale_threshold_seconds: int = DEFAULT_STALE_THRESHOLD_SECONDS) -> None:
        self._path = path
        self._stale_threshold = stale_threshold_seconds

    def read(self, now: datetime | None = None) -> HeartbeatView:
        anchor = now if now is not None else datetime.now(UTC)

        if not self._path.exists():
            return self._unavailable(parse_error=False)

        try:
            raw = orjson.loads(self._path.read_bytes())
        except ValueError:
            return self._unavailable(parse_error=True)

        snapshot = heartbeat_from_payload(raw)
        if snapshot is None:
            return self._unavailable(parse_error=True)

        try:
            ts = datetime.fromisoformat(snapshot.ts)
        except ValueError:  # pragma: no cover - guard for malformed daemon ts; payload-level parse handles 99% case
            return self._unavailable(parse_error=True)

        age = (anchor - ts).total_seconds()
        return HeartbeatView(
            ts=ts,
            tick=snapshot.tick,
            cex=tuple(snapshot.cex),
            dex=tuple(snapshot.dex),
            age_seconds=age,
            stale=age > self._stale_threshold,
            parse_error=False,
            errors_last_hour=snapshot.errors_last_hour,
            errors_by_window=snapshot.errors_by_window,
            rate_budget=snapshot.rate_budget,
            phase=snapshot.phase,
            phase_elapsed_seconds=_elapsed_since(snapshot.phase_started_at, anchor),
            phase_overruns=snapshot.phase_overruns,
            last_overrun_phase=snapshot.last_overrun_phase,
            last_overrun_ts=_parse_ts(snapshot.last_overrun_ts),
        )

    @staticmethod
    def _unavailable(*, parse_error: bool) -> HeartbeatView:
        return HeartbeatView(
            ts=None,
            tick=None,
            cex=(),
            dex=(),
            age_seconds=None,
            stale=True,
            parse_error=parse_error,
            errors_last_hour=None,
            errors_by_window=None,
            rate_budget=None,
        )
