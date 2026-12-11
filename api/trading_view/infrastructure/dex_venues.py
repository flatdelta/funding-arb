"""Per-mode lookup of which exchanges are DEXes."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from threading import Lock

import orjson

from shared.exchange_categories import DEX_VENUES


class DexVenuesRegistry:
    """Resolves the set of DEX exchange names for a bot mode."""

    def __init__(self, paths: Mapping[str, Path]) -> None:
        self._paths: dict[str, Path] = dict(paths)
        self._cache: dict[str, frozenset[str] | None] = {}
        self._cache_mtime: dict[str, int] = {}
        self._lock = Lock()

    def known_modes(self) -> set[str]:  # pragma: no cover - convenience getter (mirrors path_registry)
        return set(self._paths)

    def for_mode(self, mode: str) -> frozenset[str] | None:
        """Return the lower-cased DEX venue set for ``mode``."""
        config_venues = self._load_config_venues(mode)
        merged = DEX_VENUES | (config_venues or frozenset())
        return frozenset(merged) if merged else None

    def _load_config_venues(self, mode: str) -> frozenset[str] | None:
        path = self._paths.get(mode)
        if path is None:
            return None
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:  # pragma: no cover - file removed between scan and stat
            with self._lock:
                self._cache[mode] = None
                self._cache_mtime[mode] = 0
            return None

        with self._lock:
            if self._cache_mtime.get(mode) == mtime and mode in self._cache:  # pragma: no cover - cache hit
                return self._cache[mode]

        venues = _parse_dex_venues(path)
        with self._lock:
            self._cache[mode] = venues
            self._cache_mtime[mode] = mtime
        return venues


def _parse_dex_venues(path: Path) -> frozenset[str] | None:
    try:
        payload = orjson.loads(path.read_bytes())
    except OSError, ValueError:  # pragma: no cover - corrupt config guard
        return None
    if not isinstance(payload, Mapping):  # pragma: no cover - non-object JSON guard
        return None
    raw = payload.get("trading_dex")
    if not isinstance(raw, list):  # pragma: no cover - missing/invalid trading_dex guard
        return None
    out = {str(v).strip().lower() for v in raw if isinstance(v, str) and v.strip()}
    return frozenset(out) if out else None


def resolve_dex_side(
    *,
    long_exchange: str,
    short_exchange: str,
    dex_venues: frozenset[str] | None,
) -> str | None:
    """Return ``"long"`` / ``"short"`` / ``None``."""
    if dex_venues is None:
        return None
    long_l = long_exchange.lower()
    short_l = short_exchange.lower()
    long_is_dex = long_l in dex_venues
    short_is_dex = short_l in dex_venues
    if long_is_dex and not short_is_dex:
        return "long"
    if short_is_dex and not long_is_dex:
        return "short"
    return None
