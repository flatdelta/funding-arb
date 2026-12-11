"""Per-mode lookup of the taker rate a bot was configured to pay."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from threading import Lock

import orjson


# The config blocks that carry a taker rate, lowest precedence first. A venue
# listed in both wins from the later one, matching ConfigFeeProvider.
_FEE_BLOCKS = ("dex_taker_fees", "cex_taker_fees")


class TakerFeeRegistry:
    """Resolves ``{venue: taker_rate}`` for a bot mode, from its config."""

    def __init__(self, paths: Mapping[str, Path]) -> None:
        self._paths: dict[str, Path] = dict(paths)
        self._cache: dict[str, Mapping[str, float]] = {}
        self._cache_mtime: dict[str, int] = {}
        self._lock = Lock()

    def for_mode(self, mode: str) -> Mapping[str, float]:
        """Configured taker rates as fractions (0.00045 = 4.5 bps)."""
        path = self._paths.get(mode)
        if path is None:
            return {}
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:  # pragma: no cover - file removed between scan and stat
            with self._lock:
                self._cache[mode] = {}
                self._cache_mtime[mode] = 0
            return {}

        with self._lock:
            if self._cache_mtime.get(mode) == mtime and mode in self._cache:  # pragma: no cover - cache hit
                return self._cache[mode]

        rates = _parse_taker_fees(path)
        with self._lock:
            self._cache[mode] = rates
            self._cache_mtime[mode] = mtime
        return rates


def _parse_taker_fees(path: Path) -> dict[str, float]:
    try:
        payload = orjson.loads(path.read_bytes())
    except OSError, ValueError:  # pragma: no cover - corrupt config guard
        return {}
    if not isinstance(payload, Mapping):  # pragma: no cover - non-object JSON guard
        return {}
    rates: dict[str, float] = {}
    for block in _FEE_BLOCKS:
        raw = payload.get(block)
        if not isinstance(raw, Mapping):
            continue
        for venue, rate in raw.items():
            # A negative rate is a rebate the friction report has no way to
            # verify, and a non-number is a typo; both are dropped rather than
            # allowed to reduce a cost estimate. Zero is kept: lighter really
            # does charge nothing, and that is a measured fact.
            if isinstance(rate, bool) or not isinstance(rate, (int, float)):
                continue
            if rate < 0:
                continue
            rates[str(venue).strip().lower()] = float(rate)
    return rates
