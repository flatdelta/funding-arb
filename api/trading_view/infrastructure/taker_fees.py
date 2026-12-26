"""Per-mode lookup of the taker rate a bot was configured to pay."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from threading import Lock

from api.api_platform.infrastructure.engine_config import read_engine_config, taker_fees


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

        rates = taker_fees(read_engine_config(path))
        with self._lock:
            self._cache[mode] = rates
            self._cache_mtime[mode] = mtime
        return rates
