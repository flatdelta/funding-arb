"""Book protocols for the three venues that do not simply speak JSON."""

from __future__ import annotations

import gzip
import json

import aiohttp

from data_daemon.infrastructure.exchanges.book_stream import BookStream


class KucoinBookStream(BookStream):
    """``/contractMarket/level2Depth50``: 50 levels, one topic per market."""

    max_per_connection = 100
    pace_sec = 0.02
    drain_sec = 30.0

    # The token response carries pingInterval=18000ms.
    ping_interval_sec = 15.0
    ping_message = {"id": "ping", "type": "ping"}

    def __init__(self) -> None:
        super().__init__("kucoin")

    async def url_for(self, markets: list[str]) -> str:
        async with (
            aiohttp.ClientSession() as session,
            session.post("https://api-futures.kucoin.com/api/v1/bullet-public") as resp,
        ):
            payload = await resp.json(content_type=None)
        data = (payload or {}).get("data") or {}
        servers = data.get("instanceServers") or []
        if not servers or not data.get("token"):
            raise RuntimeError("kucoin refused a public websocket token")
        return f"{servers[0]['endpoint']}?token={data['token']}"

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        return [
            {
                "id": str(i),
                "type": "subscribe",
                "topic": f"/contractMarket/level2Depth50:{m}",
                "response": False,
            }
            for i, m in enumerate(markets)
        ]

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        if frame.get("type") != "message":
            return None
        topic = str(frame.get("topic") or "")
        data = frame.get("data") or {}
        if ":" not in topic:
            return None
        return topic.split(":", 1)[1], data.get("bids") or [], data.get("asks") or []


class _GzipBookStream(BookStream):
    """Shared transport for the two venues that compress every frame."""

    def decode(self, msg: aiohttp.WSMessage) -> dict | None:
        if msg.type is aiohttp.WSMsgType.BINARY:
            return self.from_text(gzip.decompress(msg.data).decode())
        if msg.type is aiohttp.WSMsgType.TEXT:
            return self.from_text(msg.data)
        raise RuntimeError(f"{self.venue} ws closed: {msg.type}")

    def from_text(self, text: str) -> dict | None:
        """The decompressed payload as an object. Not always JSON."""
        return json.loads(text)  # type: ignore[no-any-return]


class HtxBookStream(_GzipBookStream):
    """``market.<code>.depth.step0``: 150 levels, gzip, one sub per market."""

    max_per_connection = 100
    pace_sec = 0.02
    drain_sec = 30.0

    def __init__(self) -> None:
        super().__init__("htx")

    async def url_for(self, markets: list[str]) -> str:
        return "wss://api.hbdm.com/linear-swap-ws"

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        return [{"sub": f"market.{m}.depth.step0", "id": m} for m in markets]

    async def on_frame(self, ws: aiohttp.ClientWebSocketResponse, frame: dict) -> None:
        if "ping" in frame:
            await ws.send_json({"pong": frame["ping"]})

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        channel = str(frame.get("ch") or "")
        tick = frame.get("tick")
        if not channel.startswith("market.") or not isinstance(tick, dict):
            return None
        return channel.split(".")[1], tick.get("bids") or [], tick.get("asks") or []


class BingxBookStream(_GzipBookStream):
    """``<code>@depth20``: 20 levels, gzip, one sub per market."""

    max_per_connection = 100
    pace_sec = 0.02
    drain_sec = 30.0

    def __init__(self) -> None:
        super().__init__("bingx")

    async def url_for(self, markets: list[str]) -> str:
        return "wss://open-api-swap.bingx.com/swap-market"

    def subscribe_messages(self, markets: list[str]) -> list[dict]:
        return [{"id": m, "reqType": "sub", "dataType": f"{m}@depth20"} for m in markets]

    def from_text(self, text: str) -> dict | None:
        """The heartbeat arrives compressed like everything else, so it is a gzip frame containing the
        four characters ``Ping``. Handing that to a JSON parser is what silently emptied this venue.
        """
        stripped = text.strip()
        if not stripped.startswith("{"):
            return {"__text__": stripped}
        return json.loads(stripped)  # type: ignore[no-any-return]

    async def on_frame(self, ws: aiohttp.ClientWebSocketResponse, frame: dict) -> None:
        if frame.get("__text__") == "Ping":
            await ws.send_str("Pong")

    def parse(self, frame: dict) -> tuple[str, list, list] | None:
        data_type = str(frame.get("dataType") or "")
        data = frame.get("data")
        if "@depth" not in data_type or not isinstance(data, dict):
            return None
        return data_type.split("@")[0], data.get("bids") or [], data.get("asks") or []
