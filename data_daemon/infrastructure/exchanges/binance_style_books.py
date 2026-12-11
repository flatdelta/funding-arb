"""Order books over Binance-style depth streams, for every venue that speaks the dialect."""

from __future__ import annotations

from data_daemon.infrastructure.exchanges.book_stream import BookStream


# The venue documents a ceiling of 200 streams for one connection.
_MAX_STREAMS = 200

# Documented valid levels are 5, 10 and 20; 20 matches the REST limit the
# enrichment pass already used, so the number does not change meaning.
_DEPTH_LEVELS = 20


class BinanceStyleBookStream(BookStream):
    """Cached reader for ``<symbol>@depth20``, chunked across connections."""

    max_per_connection = _MAX_STREAMS

    # Where the arrival curve flattens on the venue with a quiet tail.
    drain_sec = 12.0

    def __init__(self, venue: str, ws_base: str) -> None:
        super().__init__(venue)
        self._ws_base = ws_base

    async def url_for(self, markets: list[str]) -> str:
        """Streams live in the URL, so nothing is ever sent to the venue."""
        return self._ws_base + "/".join(f"{s.lower()}@depth{_DEPTH_LEVELS}" for s in markets)

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        data = frame.get("data") or {}
        symbol = data.get("s")
        if not symbol:
            return None
        return str(symbol).upper(), data.get("b") or [], data.get("a") or []
