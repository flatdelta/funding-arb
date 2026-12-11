"""Watchlist aggregate - owns TTL expiry, pair tracking, and enrichment queries."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass
class EnrichmentPair:
    """A (symbol, dex, cex) triplet that should be enriched with real orderbook data."""

    symbol: str
    dex: str
    cex: str


class Watchlist:
    """Tracks symbols that recently showed arbitrage opportunities."""

    def __init__(
        self,
        entries: dict[str, dict[str, datetime]] | None = None,
        ttl_hours: int = 48,
    ) -> None:
        # {symbol: {"dex:cex": last_seen_dt, ...}}
        self._entries: dict[str, dict[str, datetime]] = entries or {}
        self._ttl_hours = ttl_hours

    # commands

    def add_pair(self, symbol: str, dex: str, cex: str) -> None:
        """Record an opportunity sighting for this pair."""
        if symbol not in self._entries:
            self._entries[symbol] = {}
        self._entries[symbol][f"{dex}:{cex}"] = datetime.now(UTC)

    def expire(self) -> int:
        """Remove entries older than TTL. Returns count of expired pairs."""
        cutoff = datetime.now(UTC) - timedelta(hours=self._ttl_hours)
        expired_count = 0
        empty_syms: list[str] = []

        for sym, pairs in self._entries.items():
            stale = [k for k, ts in pairs.items() if ts < cutoff]
            for k in stale:
                del pairs[k]
                expired_count += 1
            if not pairs:
                empty_syms.append(sym)

        for sym in empty_syms:
            del self._entries[sym]

        return expired_count

    # queries

    def enrichment_pairs(self) -> list[EnrichmentPair]:
        """All active (symbol, dex, cex) triplets for orderbook enrichment."""
        result: list[EnrichmentPair] = []
        for symbol, pairs in self._entries.items():
            for pair_key in pairs:
                parts = pair_key.split(":")
                if len(parts) == 2:  # pragma: no cover - guard against malformed legacy keys
                    result.append(EnrichmentPair(symbol=symbol, dex=parts[0], cex=parts[1]))
        return result

    def enriched_exchanges(self) -> set[tuple[str, str]]:
        """Set of (symbol, exchange) pairs covered by the watchlist."""
        result: set[tuple[str, str]] = set()
        for sym, pairs in self._entries.items():
            for pair_key in pairs:
                parts = pair_key.split(":")
                if len(parts) == 2:  # pragma: no cover - guard against malformed legacy keys
                    result.add((sym, parts[0]))  # DEX
                    result.add((sym, parts[1]))  # CEX
        return result

    @property
    def symbols(self) -> set[str]:
        return set(self._entries.keys())

    @property
    def total_pairs(self) -> int:
        return sum(len(p) for p in self._entries.values())

    def is_empty(self) -> bool:
        return not self._entries

    # serialization support

    def to_raw(self) -> dict[str, dict[str, datetime]]:
        return {sym: dict(pairs) for sym, pairs in self._entries.items()}

    @classmethod
    def from_raw(
        cls,
        data: dict[str, dict[str, datetime]],
        ttl_hours: int = 48,
    ) -> Watchlist:
        return cls(entries=data, ttl_hours=ttl_hours)
