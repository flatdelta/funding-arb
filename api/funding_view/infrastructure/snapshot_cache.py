"""Process-local snapshot cache for ``GetFundingSnapshotInteractor``."""

from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from api.funding_view.domain.views import FundingSnapshotView


_CACHE_CAPACITY = 32
_DEFAULT_FRAGMENTS_TTL_S = 5.0


@dataclass(frozen=True, slots=True)
class _CacheKey:
    fragment_paths: frozenset[str]
    symbols: frozenset[str] | None
    exchanges: frozenset[str] | None
    avg_window_hours: int


class SnapshotCache:
    """Thread-safe LRU keyed on ``(set of dataset fragments, filters, window)``."""

    def __init__(
        self,
        parquet_root: Path,
        capacity: int = _CACHE_CAPACITY,
        *,
        fragments_ttl_s: float = _DEFAULT_FRAGMENTS_TTL_S,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        # `parquet_root` is the dataset directory (`<root>/dt=YYYY-MM-DD/*.parquet`).
        self._root = parquet_root
        self._capacity = capacity
        self._fragments_ttl_s = fragments_ttl_s
        self._time_fn = time_fn
        self._lock = Lock()
        # Keyed by object (not _CacheKey) so the class structurally satisfies
        # SnapshotCachePort, whose put() takes the opaque key get() handed back
        # (#9). The real keys are always _CacheKey instances built in get().
        self._items: OrderedDict[object, list[FundingSnapshotView]] = OrderedDict()
        # ``(fragment_paths, scanned_at_monotonic)`` - populated lazily.
        self._fragments_cache: tuple[frozenset[str], float] | None = None

    def get(
        self,
        *,
        symbols: Iterable[str] | None,
        exchanges: Iterable[str] | None,
        avg_window_hours: int,
    ) -> tuple[_CacheKey | None, list[FundingSnapshotView] | None]:
        """Return (key, hit) or (key, None) - key is needed by ``put`` so the caller doesn't
        double-scan the directory.
        """
        fragment_paths = self._fragment_paths()
        if fragment_paths is None:
            # Missing dataset - let the caller hit the reader and surface 503.
            return None, None
        key = _CacheKey(
            fragment_paths=fragment_paths,
            symbols=frozenset(symbols) if symbols else None,
            exchanges=frozenset(exchanges) if exchanges else None,
            avg_window_hours=avg_window_hours,
        )
        with self._lock:
            hit = self._items.get(key)
            if hit is not None:  # pragma: no cover - cache-hit branch (LRU path covered by put())
                self._items.move_to_end(key)
                return key, list(hit)
        return key, None

    def put(self, key: object, value: list[FundingSnapshotView]) -> None:
        with self._lock:
            self._items[key] = list(value)
            self._items.move_to_end(key)
            while len(self._items) > self._capacity:  # pragma: no cover - LRU eviction beyond test capacity
                self._items.popitem(last=False)

    def current_id(
        self,
        *,
        symbols: Iterable[str] | None,
        exchanges: Iterable[str] | None,
        avg_window_hours: int,
    ) -> str | None:
        """Stable hash of the inputs that determine the snapshot response - suitable as an ETag."""
        paths = self._fragment_paths()
        if paths is None:
            return None
        return _hash_inputs(
            paths,
            frozenset(symbols) if symbols else None,
            frozenset(exchanges) if exchanges else None,
            avg_window_hours,
        )

    def _fragment_paths(self) -> frozenset[str] | None:
        """Return the current fragment set, rescanning at most once per ``fragments_ttl_s``. Returns
        ``None`` when the dataset directory is missing - callers must treat that as a 503 path.
        """
        now = self._time_fn()
        with self._lock:
            cached = self._fragments_cache
            if cached is not None and (now - cached[1]) < self._fragments_ttl_s:
                return cached[0]
        # rglob outside the lock - disk I/O shouldn't serialise unrelated lookups.
        if not self._root.exists():
            return None
        paths = frozenset(str(p) for p in self._root.rglob("*.parquet"))
        with self._lock:
            self._fragments_cache = (paths, self._time_fn())
        return paths


def _hash_inputs(
    fragment_paths: frozenset[str],
    symbols: frozenset[str] | None,
    exchanges: frozenset[str] | None,
    avg_window_hours: int,
) -> str:
    """Lower 16 hex chars of SHA-256 over the snapshot inputs."""
    h = hashlib.sha256()
    h.update(b"|fragments|")
    for path in sorted(fragment_paths):
        h.update(path.encode())
        h.update(b"\0")
    h.update(b"|symbols|")
    if symbols is not None:
        for s in sorted(symbols):
            h.update(s.encode())
            h.update(b"\0")
    h.update(b"|exchanges|")
    if exchanges is not None:
        for e in sorted(exchanges):
            h.update(e.encode())
            h.update(b"\0")
    h.update(b"|window|")
    h.update(str(avg_window_hours).encode())
    return h.hexdigest()[:16]
