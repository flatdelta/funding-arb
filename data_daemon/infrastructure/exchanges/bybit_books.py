"""Bybit order books - the whole venue on one connection."""

from __future__ import annotations

import json

from data_daemon.infrastructure.exchanges.book_stream import BookStream


_WS_URL = "wss://stream.bybit.com/v5/public/linear"

# Fifty levels a side, and more than the REST path it replaces asked for.
_DEPTH = 50

# The venue's stated ceiling on one connection's args array.
_MAX_ARGS_CHARS = 21_000


def _topic(symbol: str) -> str:
    return f"orderbook.{_DEPTH}.{symbol}"


class BybitBookStream(BookStream):
    """Cached reader for ``orderbook.50.<symbol>``."""

    drain_sec = 15.0

    # The venue documents a ping every 20 seconds. A read here is normally two
    # seconds long, so this never mattered until a dozen venues were reading at
    # once and the connection sat idle past that limit - the venue then closes
    # it and the whole of bybit reads 35%.
    ping_interval_sec = 15.0
    ping_message = {"op": "ping"}

    def __init__(self) -> None:
        super().__init__("bybit")

    max_per_connection = 100

    def chunks(self, markets: list[str]) -> list[list[str]]:
        """Split by market count first, then by the venue's args limit."""
        parts: list[list[str]] = []
        for part in super().chunks(markets):
            current: list[str] = []
            for symbol in part:
                candidate = [*current, symbol]
                if current and len(json.dumps([_topic(s) for s in candidate])) > _MAX_ARGS_CHARS:
                    parts.append(current)
                    current = [symbol]
                else:
                    current = candidate
            # Always non-empty: super().chunks never yields an empty part, and
            # any symbol lands in `current` one way or the other.
            parts.append(current)
        return parts

    async def url_for(self, markets: list[str]) -> str:
        return _WS_URL

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        return [{"op": "subscribe", "args": [_topic(s) for s in markets]}]

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        if frame.get("type") != "snapshot":
            return None
        data = frame.get("data") or {}
        symbol = data.get("s")
        if not symbol:
            return None
        return str(symbol), data.get("b") or [], data.get("a") or []
