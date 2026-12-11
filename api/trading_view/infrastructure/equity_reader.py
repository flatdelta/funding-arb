"""The dashboard wants ``equity_usd`` for ``/pnl/summary`` and ``/positions/open`` so the UI can render
component / equity ratios. We define equity simply.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from threading import Lock

import orjson


class InitialCapitalReader:
    """Reads ``initial_capital`` per-mode with mtime-keyed caching."""

    def __init__(self, paths: Mapping[str, Path]) -> None:
        self._paths: dict[str, Path] = dict(paths)
        self._cache: dict[str, float | None] = {}
        self._mtime: dict[str, int] = {}
        self._lock = Lock()

    def for_mode(self, mode: str) -> float | None:
        path = self._paths.get(mode)
        if path is None:
            return None
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            return None
        with self._lock:
            if self._mtime.get(mode) == mtime and mode in self._cache:  # pragma: no cover - cache hit
                return self._cache[mode]
        value = _parse_initial_capital(path)
        with self._lock:
            self._cache[mode] = value
            self._mtime[mode] = mtime
        return value


def _parse_initial_capital(path: Path) -> float | None:
    try:
        payload = orjson.loads(path.read_bytes())
    except OSError, ValueError:
        return None
    if not isinstance(payload, Mapping):  # pragma: no cover - guards against non-dict JSON top-level
        return None
    raw = payload.get("initial_capital")
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    return None
