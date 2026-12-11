"""Backpack's top of book for every perp, over one socket."""

from __future__ import annotations

import asyncio
import json

import aiohttp
import structlog

from data_daemon.infrastructure.exchanges.book_stream import SNAPSHOT_TTL_SEC as _SNAPSHOT_TTL_SEC


log = structlog.get_logger()

_WS_URL = "wss://ws.backpack.exchange/"


# How long to keep collecting first frames after subscribing. bookTicker
# publishes on change, so the tail of the universe is the quiet markets;
# waiting for all of them would hold the collection cycle for nothing.
_DRAIN_SEC = 20.0

_WS_TIMEOUT_SEC = 25.0


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


class BackpackBookTicker:
    """Cached reader for ``bookTicker`` across every market at once."""

    def __init__(self) -> None:
        self._quotes: dict[str, tuple[float, float]] = {}
        self._read_at: float = 0.0
        self._log = log.bind(exchange="backpack")

    async def snapshot(self, symbols: list[str]) -> dict[str, tuple[float, float]]:
        """Top of book per market, re-read at most once per TTL."""
        if not symbols:
            return {}
        now = asyncio.get_running_loop().time()
        if self._quotes and (now - self._read_at) < _SNAPSHOT_TTL_SEC:
            return self._quotes
        quotes = await self._read(symbols)
        if quotes:
            self._quotes = quotes
            self._read_at = now
        return quotes

    async def _read(self, symbols: list[str]) -> dict[str, tuple[float, float]]:
        quotes: dict[str, tuple[float, float]] = {}
        complete = asyncio.Event()
        async with aiohttp.ClientSession() as session, session.ws_connect(_WS_URL, heartbeat=None) as ws:
            reader = asyncio.ensure_future(self._collect(ws, quotes, len(symbols), complete))
            waiter = asyncio.ensure_future(complete.wait())
            try:
                # One message names every stream; the venue accepts the whole
                # universe in a single subscribe.
                await ws.send_json({"method": "SUBSCRIBE", "params": [f"bookTicker.{s}" for s in symbols]})
                await asyncio.wait({reader, waiter}, timeout=_DRAIN_SEC, return_when=asyncio.FIRST_COMPLETED)
                if reader.done():
                    reader.result()
            finally:
                waiter.cancel()
                reader.cancel()
        missing = len(symbols) - len(quotes)
        if missing:
            self._log.info("backpack_quiet_markets", markets=missing, of=len(symbols))
        return quotes

    @staticmethod
    async def _collect(
        ws: aiohttp.ClientWebSocketResponse,
        quotes: dict[str, tuple[float, float]],
        expected: int,
        complete: asyncio.Event,
    ) -> None:
        """First frame per market wins; later ones are the same picture."""
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=_WS_TIMEOUT_SEC)
            if msg.type is not aiohttp.WSMsgType.TEXT:
                raise RuntimeError(f"backpack ws closed: {msg.type}")
            data = (json.loads(msg.data) or {}).get("data") or {}
            symbol = data.get("s")
            bid = _to_float(data.get("b"))
            ask = _to_float(data.get("a"))
            if not symbol or not bid or not ask or not (ask > bid > 0):
                continue
            quotes.setdefault(symbol, (bid, ask))
            if len(quotes) >= expected:
                complete.set()
