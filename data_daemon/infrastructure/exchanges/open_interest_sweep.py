"""Open interest for venues that publish it one symbol at a time."""

from __future__ import annotations

import asyncio

import aiohttp
import structlog

from data_daemon.infrastructure.exchanges.book_stream import SNAPSHOT_TTL_SEC, fresh_or_empty


log = structlog.get_logger()

# One request per symbol, at a rate that leaves the budget to the bot. Four
# workers each pausing four times this keeps the aggregate near 1/_PACE_SEC -
# about 380 requests a minute against a 2400 ceiling, or 16% of it.
_PACE_SEC = 0.1
_WORKERS = 4

# Deliberately FOUR TIMES the shared sweep TTL, not a drifted copy of it: this
# sweep is per-symbol REST against the budget aster shares with order
# placement, so holding the snapshot 4x longer buys a 4x cheaper venue bill,
# and open interest moves on minutes, not seconds.
_TTL_SEC = 4 * SNAPSHOT_TTL_SEC

_TIMEOUT_SEC = 10.0


class OpenInterestSweep:
    """Cached per-symbol open-interest sweep, reported in USD."""

    def __init__(
        self,
        venue: str,
        url: str,
        pace_sec: float = _PACE_SEC,
        payload_path: tuple[str, ...] = ("openInterest",),
        unit: str = "base",
    ) -> None:
        if unit not in ("base", "usd"):
            raise ValueError(f"unit must be 'base' or 'usd', got {unit!r}")
        self.venue = venue
        self._url = url
        self._pace_sec = pace_sec
        # Where the number sits in the response. binance answers flat, bingx
        # wraps everything in `data`.
        self._payload_path = payload_path
        # What the venue's number MEANS: "base" needs this cycle's mids to
        # become USD, "usd" already is. A venue fact, so it lives on the
        # venue's sweep rather than in every caller.
        self.unit = unit
        self._values: dict[str, float] = {}
        self._read_at: float = 0.0
        self._log = log.bind(exchange=venue)

    def cached(self) -> dict[str, float]:
        """What the last sweep produced, without spending a request."""
        return fresh_or_empty(self._values, self._read_at, venue=self.venue)

    async def snapshot(self, symbols: list[str], mids: dict[str, float] | None = None) -> dict[str, float]:
        """Open interest per symbol in USD, re-swept once per TTL."""
        if self.unit == "base" and mids is None:
            raise ValueError(f"{self.venue} reports open interest in base tokens; pass mids")
        if not symbols:
            return {}
        if self.unit == "base" and mids and not any(s in mids for s in symbols):
            # Keys must be the same vocabulary (native ids on binance, plain
            # symbols on aster). Zero overlap is a caller bug, and without this
            # check it presents as a venue with no open interest - the same
            # silent-empty shape that hid the duplicate _fetch_bulk_oi for an
            # afternoon.
            raise ValueError(f"{self.venue}: mids share no keys with the requested symbols - key mismatch?")
        now = asyncio.get_running_loop().time()
        if self._values and (now - self._read_at) < _TTL_SEC:
            return self._values
        values: dict[str, float] = {}
        failures = 0
        queue: asyncio.Queue[str] = asyncio.Queue()
        for symbol in symbols:
            queue.put_nowait(symbol)

        async def worker(session: aiohttp.ClientSession) -> None:
            nonlocal failures
            while True:
                try:
                    symbol = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                value = await self._one(session, symbol)
                if value is None:
                    failures += 1
                elif value > 0:
                    values[symbol] = value
                if self._pace_sec:
                    await asyncio.sleep(self._pace_sec * _WORKERS)

        async with aiohttp.ClientSession() as session:
            await asyncio.gather(*(worker(session) for _ in range(_WORKERS)))
        if failures:
            self._log.info("open_interest_missing", markets=failures, of=len(symbols))
        if self.unit == "base":
            values = {
                symbol: amount * mid for symbol, amount in values.items() if (mid := (mids or {}).get(symbol, 0.0)) > 0
            }
        if values:
            self._values = values
            self._read_at = now
        return values

    async def _one(self, session: aiohttp.ClientSession, symbol: str) -> float | None:
        try:
            async with session.get(
                self._url,
                params={"symbol": symbol},
                timeout=aiohttp.ClientTimeout(total=_TIMEOUT_SEC),
            ) as resp:
                payload = await resp.json(content_type=None)
        except Exception as exc:  # pragma: no cover - per-symbol transient guard
            self._log.debug("open_interest_failed", symbol=symbol, error=str(exc)[:120])
            return None
        node: object = payload
        for key in self._payload_path:
            if not isinstance(node, dict):
                return None
            node = node.get(key)
        try:
            return float(node)  # type: ignore[arg-type]
        except TypeError, ValueError:
            return None
