"""The venue's own request-budget counter, read instead of guessed."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

import structlog

from shared.json_contracts import RateBudgetEntry


log = structlog.get_logger()

# Hold elastic collection when the venue reports this share of its budget
# spent. 0.70 means: leave at least 30% for the bot.
RESERVE_PCT = 0.70


@dataclass(frozen=True, slots=True)
class BudgetReading:
    """One venue's counter at one moment, normalised to used-of-limit."""

    used: float
    limit: float
    at: str  # ISO-8601

    @property
    def pct(self) -> float:
        return self.used / self.limit if self.limit > 0 else 0.0


@dataclass(frozen=True, slots=True)
class _UsedHeader:
    """Venue reports weight USED; the limit is documented, not sent."""

    header: str
    limit: float


@dataclass(frozen=True, slots=True)
class _RemainHeader:
    """Venue reports what REMAINS; the limit rides another header or a documented constant."""

    header: str
    limit_header: str | None
    limit_fallback: float


# What each venue answers.
_VENUES: dict[str, _UsedHeader | _RemainHeader] = {
    "binance": _UsedHeader("x-mbx-used-weight-1m", 2400.0),
    # binance-family fapi; same header, same documented budget. Peaks at 39
    # during a full collection cycle - the sweep and sockets keep it nearly
    # idle.
    "aster": _UsedHeader("x-mbx-used-weight-1m", 2400.0),
    # Measured: remain=198, limit=200 (per endpoint group, 10s window).
    "gate": _RemainHeader("x-gate-ratelimit-requests-remain", "x-gate-ratelimit-limit", 200.0),
    # Measured: remain=19 with no limit header; bitget documents 20/s on public
    # market endpoints.
    "bitget": _RemainHeader("x-mbx-used-remain-limit", None, 20.0),
}


def read_budget(venue: str, headers: Mapping[str, str] | None) -> BudgetReading | None:
    """The venue's counter out of one response's headers, or None."""
    spec = _VENUES.get(venue)
    if spec is None or not headers:
        return None
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    raw = lowered.get(spec.header)
    if raw is None:
        return None
    try:
        value = float(raw)
    except TypeError, ValueError:
        return None
    at = datetime.now(UTC).isoformat()
    if isinstance(spec, _UsedHeader):
        return BudgetReading(used=value, limit=spec.limit, at=at)
    limit = spec.limit_fallback
    if spec.limit_header is not None:
        with contextlib.suppress(TypeError, ValueError):
            limit = float(lowered.get(spec.limit_header, limit))
    return BudgetReading(used=max(limit - value, 0.0), limit=limit, at=at)


class RateBudgetBoard:
    """Latest reading per venue; written by collectors, read by the heartbeat and the hold decision."""

    def __init__(self, reserve_pct: float = RESERVE_PCT) -> None:
        self._reserve_pct = reserve_pct
        self._readings: dict[str, BudgetReading] = {}

    def record(self, venue: str, headers: Mapping[str, str] | None) -> BudgetReading | None:
        reading = read_budget(venue, headers)
        if reading is not None:
            self._readings[venue] = reading
        return reading

    def should_hold(self, venue: str) -> bool:
        """True when the venue's last reading crossed the reserve."""
        reading = self._readings.get(venue)
        if reading is None:
            return False
        if reading.pct >= self._reserve_pct:
            log.warning(
                "rate_budget_hold",
                exchange=venue,
                used=reading.used,
                limit=reading.limit,
                pct=round(reading.pct * 100, 1),
            )
            return True
        return False

    def snapshot(self) -> dict[str, dict[str, float | str]] | None:
        """Heartbeat payload: ``{venue: {used, limit, pct, at}}``."""
        if not self._readings:
            return None
        return {
            venue: asdict(RateBudgetEntry(used=r.used, limit=r.limit, pct=round(r.pct * 100, 1), at=r.at))
            for venue, r in sorted(self._readings.items())
        }
