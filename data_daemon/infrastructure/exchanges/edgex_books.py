"""edgeX order books - all of them, on the connection we already open."""

from __future__ import annotations

from typing import Any

import aiohttp

from data_daemon.infrastructure.exchanges.book_stream import BookStream, _to_float


_WS_URL = "wss://edgex-quote-prod-v2.edgex.exchange/api/v1/public/ws"

# Fifteen levels a side, the channel's own depth.
_LEVELS = 15


class EdgexBookStream(BookStream):
    """Cached reader for ``depth.{contractId}.15``, keyed by contract id."""

    pace_sec = 0.02
    drain_sec = 20.0

    def __init__(self) -> None:
        super().__init__("edgex")

    async def url_for(self, markets: list[str]) -> str:
        return _WS_URL

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        return [{"type": "subscribe", "channel": f"depth.{m}.{_LEVELS}"} for m in markets]

    async def on_frame(self, ws: aiohttp.ClientWebSocketResponse, frame: dict) -> None:
        if frame.get("type") == "ping":
            await ws.send_json({"type": "pong", "time": frame.get("time")})

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        if frame.get("type") != "quote-event":
            return None
        channel = str(frame.get("channel") or "")
        if not channel.startswith("depth."):
            return None
        rows = (frame.get("content") or {}).get("data") or []
        book = rows[0] if rows and isinstance(rows[0], dict) else {}
        contract = channel.split(".")[1]
        return contract, book.get("bids") or [], book.get("asks") or []

    def level(self, raw: Any) -> tuple[float, float] | None:
        """``{"price": ..., "size": ...}`` on v2; v1 sent arrays."""
        if isinstance(raw, dict):
            price = _to_float(raw.get("price"))
            size = _to_float(raw.get("size"))
        else:
            return super().level(raw)
        return (price, size) if price and price > 0 and size is not None else None
