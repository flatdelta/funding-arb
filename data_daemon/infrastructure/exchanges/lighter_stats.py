"""Lighter's whole universe in one socket message."""

from __future__ import annotations

import asyncio
import json

import aiohttp
import structlog

from data_daemon.infrastructure.exchanges.book_stream import SNAPSHOT_TTL_SEC as _SNAPSHOT_TTL_SEC


log = structlog.get_logger()

_WS_URL = "wss://mainnet.zklighter.elliot.ai/stream"


_WS_TIMEOUT_SEC = 20.0


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


class LighterMarketStats:
    """Cached reader for the ``market_stats:all`` channel."""

    def __init__(self) -> None:
        self._rows: dict[str, dict] = {}
        self._read_at: float = 0.0
        self._log = log.bind(exchange="lighter")

    async def snapshot(self) -> dict[str, dict]:
        """Every market's stats, re-read at most once per TTL."""
        now = asyncio.get_running_loop().time()
        if self._rows and (now - self._read_at) < _SNAPSHOT_TTL_SEC:
            return self._rows
        rows = await self._read()
        if rows:
            self._rows = rows
            self._read_at = now
        return rows

    async def _read(self) -> dict[str, dict]:
        async with aiohttp.ClientSession() as session, session.ws_connect(_WS_URL, heartbeat=None) as ws:
            await ws.send_json({"type": "subscribe", "channel": "market_stats/all"})
            while True:
                msg = await asyncio.wait_for(ws.receive(), timeout=_WS_TIMEOUT_SEC)
                if msg.type is not aiohttp.WSMsgType.TEXT:
                    raise RuntimeError(f"lighter ws closed: {msg.type}")
                payload = json.loads(msg.data)
                # The subscribe ack carries the first full snapshot; a later
                # `update/market_stats` frame would do as well.
                if "market_stats" not in str(payload.get("type") or ""):
                    continue
                stats = payload.get("market_stats")
                if not isinstance(stats, dict):
                    continue
                return {
                    f"{row['symbol']}USDT": row
                    for row in stats.values()
                    if isinstance(row, dict) and row.get("symbol")
                }

    @staticmethod
    def bid_ask(row: dict) -> tuple[float, float]:
        """``(bid, ask)``, or zeros when the market is not two-sided."""
        bid = _to_float(row.get("best_bid_price")) or 0.0
        ask = _to_float(row.get("best_ask_price")) or 0.0
        return (bid, ask) if ask > bid > 0 else (0.0, 0.0)

    @staticmethod
    def open_interest_usd(row: dict) -> float:
        """Already denominated in USD - do not multiply by price."""
        return _to_float(row.get("open_interest")) or 0.0
