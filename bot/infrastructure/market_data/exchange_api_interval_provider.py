"""Determines funding settlement intervals by asking the exchange, in order of how fresh each answer
is.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from statistics import median
from typing import Any

import structlog

from bot.application.ports.clock import Clock
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.profiles import try_profile_for
from shared.ccxt_attribution import apply_attribution_switch


logger = structlog.get_logger()


# Intervals that real exchanges actually use. Computed gaps snap to the nearest
# member of this set.
_CANONICAL_INTERVALS: tuple[int, ...] = (1, 2, 4, 8, 12, 24)


def _protocol_fixed_interval(exch_name: str) -> int | None:
    """Return the protocol-fixed funding interval (in hours) for `exch_name`, or None if the venue's
    interval is API-resolved.
    """
    profile = try_profile_for(Exchange(exch_name))
    if profile is None:
        return None
    return profile.fixed_funding_interval_hours


# Conservative fallback when API is unreachable. 1h is the safest default: it
# produces more frequent settlements than reality for 4h/8h pairs, but the
# total accrued funding over 24h converges to approximately the same number
# (because hourly rate is already normalized). 8h fallback would be
# catastrophic for 1h pairs.
_FALLBACK_INTERVAL_HOURS = 1

# Cache TTL. Re-check the exchange once per hour.
_DEFAULT_CACHE_TTL_SECONDS = 3600

# Minimum history entries needed to reliably compute the interval.
_MIN_HISTORY_ENTRIES = 3

# How far a measured gap may sit from a canonical interval and still be
# accepted as that interval. Settlements land on the minute, so this is venue
# jitter tolerance, not rounding: anything further away is not a funding period
# we recognise and is rejected rather than snapped.
_SNAP_TOLERANCE_HOURS = 0.25


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    interval_hours: int
    computed_at: datetime
    source: str  # "api_stated", "api_current_period", "api_history", ...


class ExchangeApiIntervalProvider:
    """FundingIntervalProvider that queries exchanges via CCXT."""

    def __init__(
        self,
        *,
        clock: Clock,
        proxies: dict[str, str] | None = None,
        cache_ttl_seconds: int = _DEFAULT_CACHE_TTL_SECONDS,
    ) -> None:
        self._clock = clock
        self._proxies = proxies or {}
        self._cache_ttl = timedelta(seconds=cache_ttl_seconds)

        self._cache: dict[tuple[str, str], _CacheEntry] = {}
        self._exchanges: dict[str, Any] = {}  # lazy CCXT instances
        self._lock = asyncio.Lock()

    # FundingIntervalProvider protocol

    async def get(self, symbol: Symbol, exchange: Exchange) -> int:
        key = (str(symbol), str(exchange))
        exch_name = str(exchange).lower()
        now = self._clock.now()

        # Fast path: cached and fresh.
        entry = self._cache.get(key)
        if entry is not None and (now - entry.computed_at) < self._cache_ttl:
            return entry.interval_hours

        # Protocol-fixed exchanges (per ExchangeProfile) - answer without API.
        fixed = _protocol_fixed_interval(exch_name)
        if fixed is not None:
            self._cache[key] = _CacheEntry(fixed, now, "protocol_fixed")
            return fixed

        # Slow path: query exchange API.
        async with self._lock:
            # Double-check after acquiring lock.
            entry = self._cache.get(key)
            if entry is not None and (now - entry.computed_at) < self._cache_ttl:
                return entry.interval_hours

            interval, source = await self._detect_from_api(str(symbol), exch_name)
            self._cache[key] = _CacheEntry(interval, now, source)

            logger.info(
                "interval_resolved",
                symbol=str(symbol),
                exchange=exch_name,
                interval_h=interval,
                source=source,
            )
            return interval

    def get_cached_or_none(self, symbol: Symbol, exchange: Exchange) -> int | None:
        exch_name = str(exchange).lower()
        fixed = _protocol_fixed_interval(exch_name)
        if fixed is not None:
            return fixed

        key = (str(symbol), str(exchange))
        entry = self._cache.get(key)
        if entry is not None and (self._clock.now() - entry.computed_at) < self._cache_ttl:
            return entry.interval_hours
        return None

    # Observability

    async def audit(self) -> dict[tuple[str, str], _CacheEntry]:
        """Snapshot cache for health checks and debugging."""
        return dict(self._cache)

    # Lifecycle

    async def close(self) -> None:
        """Close all CCXT exchange sessions. Call on bot shutdown."""
        for ex in self._exchanges.values():
            try:
                close_method = getattr(ex, "close", None)
                if callable(close_method):
                    await close_method()
            except Exception:
                logger.debug("exchange_close_failed", exchange=str(ex), exc_info=True)
        self._exchanges.clear()

    # Internals

    async def _detect_from_api(self, symbol: str, exchange_name: str) -> tuple[int, str]:
        """Ask the exchange, preferring the answer that sees a cadence change soonest. See the module
        docstring for the order.
        """
        ex = await self._get_or_create_exchange(exchange_name)
        if ex is None:
            return _FALLBACK_INTERVAL_HOURS, "fallback_no_exchange"

        # Resolve to perpetual symbol (SIGN/USDT:USDT or SIGN/USDC:USDC).
        perp_symbol = _to_perp_symbol(symbol, ex)

        # Both calls answer independently and either may fail, so fetch them
        # together: two sequential round trips per held leg is what pushed the
        # simulate phase into its 30s timeout before.
        timestamps_ms, rate_info = await asyncio.gather(
            self._settled_timestamps(ex, perp_symbol, symbol, exchange_name),
            self._funding_rate_info(ex, perp_symbol, symbol, exchange_name),
        )

        # 1. The venue states its interval outright.
        stated = _interval_from_interval_field(rate_info)
        if stated is not None:
            return stated, "api_stated"

        # 2. The period we are standing in: last settled -> next announced.
        current = _interval_from_current_period(timestamps_ms, rate_info)
        if current is not None:
            return current, "api_current_period"

        # 3. Spacing of settled history. Correct for a stable cadence,
        #    late by several settlements across a change.
        if len(timestamps_ms) >= _MIN_HISTORY_ENTRIES:
            return _interval_from_timestamps_ms(timestamps_ms), "api_history"

        # 4. Alignment of the next settlement to the UTC grid.
        aligned = _interval_from_next_funding(rate_info)
        if aligned is not None:
            return aligned, "api_next_funding"

        return _FALLBACK_INTERVAL_HOURS, "fallback_api_unavailable"

    async def _settled_timestamps(
        self,
        ex: Any,
        perp_symbol: str,
        symbol: str,
        exchange_name: str,
    ) -> list[int]:
        """Ascending settlement timestamps (ms) the venue has published."""
        try:
            history = await ex.fetch_funding_rate_history(perp_symbol, limit=10)
        except Exception as exc:
            logger.warning(
                "interval_history_failed",
                symbol=symbol,
                exchange=exchange_name,
                error=repr(exc),
            )
            return []

        if not isinstance(history, list) or not history:
            logger.warning(
                "interval_history_too_short",
                symbol=symbol,
                exchange=exchange_name,
                entries=len(history) if isinstance(history, list) else 0,
            )
            return []

        timestamps_ms = sorted(h["timestamp"] for h in history if isinstance(h, dict) and h.get("timestamp"))
        if not timestamps_ms:
            logger.warning(
                "interval_history_no_timestamps",
                symbol=symbol,
                exchange=exchange_name,
                raw_entries=len(history),
            )
        return timestamps_ms

    async def _funding_rate_info(
        self,
        ex: Any,
        perp_symbol: str,
        symbol: str,
        exchange_name: str,
    ) -> dict:
        """The venue's current funding-rate record, or {} if unavailable."""
        try:
            rate_info = await ex.fetch_funding_rate(perp_symbol)
        except Exception as exc:
            logger.warning(
                "interval_rate_failed",
                symbol=symbol,
                exchange=exchange_name,
                error=repr(exc),
            )
            return {}
        return rate_info if isinstance(rate_info, dict) else {}

    async def _get_or_create_exchange(self, name: str) -> Any:
        """Lazy-create a public-only CCXT async exchange instance."""
        if name in self._exchanges:
            return self._exchanges[name]

        try:
            import ccxt.async_support as ccxt_async
        except ImportError:
            logger.error("ccxt.async_support not available")
            return None

        cls = getattr(ccxt_async, name, None)
        if cls is None:
            logger.warning("interval_unknown_ccxt_exchange", exchange=name)
            return None

        config: dict = {"enableRateLimit": True}
        proxy = self._proxies.get(name)
        if proxy:
            config["aiohttp_proxy"] = proxy

        try:
            ex = cls(config)
            apply_attribution_switch(ex)
            await ex.load_markets()
            self._exchanges[name] = ex
            logger.info("interval_exchange_initialized", exchange=name)
            return ex
        except Exception as exc:
            logger.warning(
                "interval_exchange_init_failed",
                exchange=name,
                error=repr(exc),
            )
            return None


# Pure helpers


def _snap_to_canonical(hours: float) -> int | None:
    """The canonical interval `hours` measures, or None if it measures none of them. Unlike the median
    path this refuses to snap: a gap that matches no funding period is not evidence about the
    cadence.
    """
    nearest = min(_CANONICAL_INTERVALS, key=lambda c: abs(c - hours))
    if abs(nearest - hours) <= _SNAP_TOLERANCE_HOURS:
        return nearest
    return None


def _next_funding_ms(rate_info: dict) -> int | None:
    """`nextFundingTimestamp` as an int, or None if absent or unusable."""
    next_ts = rate_info.get("nextFundingTimestamp")
    if isinstance(next_ts, bool) or not isinstance(next_ts, (int, float)):
        return None
    return int(next_ts)


def _interval_from_current_period(timestamps_ms: list[int], rate_info: dict) -> int | None:
    """The length of the funding period we are currently inside: from the last settlement the venue
    published to the next one it announced.
    """
    next_ts = _next_funding_ms(rate_info)
    if next_ts is None or not timestamps_ms:
        return None

    gap_hours = (next_ts - timestamps_ms[-1]) / 3_600_000
    if gap_hours <= 0:
        return None

    candidate = _snap_to_canonical(gap_hours)
    if candidate is None:
        return None

    if len(timestamps_ms) >= 2:
        settled = _snap_to_canonical((timestamps_ms[-1] - timestamps_ms[-2]) / 3_600_000)
        if settled is not None and candidate == settled * 2:
            return settled

    return candidate


def _interval_from_interval_field(rate_info: dict) -> int | None:
    """The interval the venue states outright, in hours. OKX returns it as milliseconds or as a string
    like "8h"; most venues omit it.
    """
    interval_field = rate_info.get("interval")
    if interval_field is None:
        return None
    try:
        if isinstance(interval_field, bool):
            return None
        if isinstance(interval_field, (int, float)) and interval_field > 0:
            hours = int(interval_field / 3_600_000)
            if hours in _CANONICAL_INTERVALS:
                return hours
        elif isinstance(interval_field, str):
            hours = int(interval_field.strip().lower().rstrip("h"))
            if hours in _CANONICAL_INTERVALS:
                return hours
    except ValueError, TypeError:
        return None
    return None


def _interval_from_timestamps_ms(timestamps_ms: list[int]) -> int:
    """Given sorted settlement timestamps in milliseconds, compute the funding interval in hours. Uses
    median gap, trimmed for outliers, snapped to nearest canonical interval.
    """
    gaps_hours: list[float] = []
    for t1, t2 in pairwise(timestamps_ms):
        gap = (t2 - t1) / 3_600_000
        if gap > 0:
            gaps_hours.append(gap)

    if not gaps_hours:
        return _FALLBACK_INTERVAL_HOURS

    med = median(gaps_hours)
    trimmed = [g for g in gaps_hours if g <= med * 1.5]
    representative = median(trimmed) if trimmed else med

    return min(_CANONICAL_INTERVALS, key=lambda c: abs(c - representative))


def _interval_from_next_funding(rate_info: dict) -> int | None:
    """Infer interval from the 'interval' field the venue states, or from where the next settlement
    falls on the UTC grid.
    """
    stated = _interval_from_interval_field(rate_info)
    if stated is not None:
        return stated

    next_ts = _next_funding_ms(rate_info)
    if next_ts is None:
        return None

    from datetime import UTC as _UTC

    next_dt = datetime.fromtimestamp(next_ts / 1000, tz=_UTC)
    hour = next_dt.hour

    if hour % 2 != 0:
        return 1
    if hour % 4 != 0:
        return 2
    if hour % 8 != 0:
        return 4
    # Divisible by 8 - ambiguous.
    return None


def _to_perp_symbol(symbol: str, exchange: Any) -> str:
    """Convert a raw symbol like 'SIGNUSDT' to the CCXT perpetual format 'SIGN/USDT:USDT' that
    correctly resolves to the futures market.
    """
    if "/" in symbol:
        return symbol

    markets = getattr(exchange, "markets", {})

    upper = symbol.upper()
    if upper.endswith("USDT") or upper.endswith("USDC"):
        base = symbol[:-4]
    else:
        return symbol

    # Try USDT perpetual first (Binance, OKX, Aster).
    perp_usdt = f"{base}/USDT:USDT"
    if perp_usdt in markets:
        return perp_usdt

    # Try USDC perpetual (Lighter).
    perp_usdc = f"{base}/USDC:USDC"
    if perp_usdc in markets:
        return perp_usdc

    return symbol
