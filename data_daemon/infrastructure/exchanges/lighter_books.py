"""Lighter order books, one connection for the whole venue."""

from __future__ import annotations

from typing import Any

from data_daemon.infrastructure.exchanges.book_stream import BookStream, _to_float


_WS_URL = "wss://mainnet.zklighter.elliot.ai/stream"


class LighterBookStream(BookStream):
    """Cached reader for ``order_book/{market_id}``, keyed by market id."""

    max_per_connection = 60
    pace_sec = 0.02
    drain_sec = 30.0

    def __init__(self) -> None:
        super().__init__("lighter")

    async def url_for(self, markets: list[str]) -> str:
        return _WS_URL

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        return [{"type": "subscribe", "channel": f"order_book/{m}"} for m in markets]

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        if "order_book" not in str(frame.get("type") or ""):
            return None
        channel = str(frame.get("channel") or "")
        book = frame.get("order_book")
        if ":" not in channel or not isinstance(book, dict):
            return None
        return channel.split(":", 1)[1], book.get("bids") or [], book.get("asks") or []

    def level(self, raw: Any) -> tuple[float, float] | None:
        if not isinstance(raw, dict):
            return None
        price = _to_float(raw.get("price"))
        size = _to_float(raw.get("size"))
        return (price, size) if price and price > 0 and size is not None else None
