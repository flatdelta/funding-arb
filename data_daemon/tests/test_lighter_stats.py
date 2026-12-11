"""Tests for the ``market_stats:all`` reader."""

from __future__ import annotations

import json

import aiohttp
import pytest

from data_daemon.infrastructure.exchanges import lighter_stats
from data_daemon.infrastructure.exchanges.lighter_stats import LighterMarketStats


def _row(symbol: str, **over: object) -> dict:
    row = {
        "symbol": symbol,
        "best_bid_price": "100.0",
        "best_ask_price": "100.5",
        "open_interest": "1000000",
    }
    row.update(over)  # type: ignore[arg-type]
    return row


class TestParsing:
    def test_open_interest_is_taken_as_usd(self) -> None:
        assert LighterMarketStats.open_interest_usd(_row("ETH", open_interest="92464159")) == (
            pytest.approx(92_464_159)
        )

    def test_missing_open_interest_reads_zero(self) -> None:
        assert LighterMarketStats.open_interest_usd({"symbol": "ETH"}) == 0.0

    def test_two_sided_market_quotes(self) -> None:
        assert LighterMarketStats.bid_ask(_row("ETH")) == (100.0, 100.5)

    @pytest.mark.parametrize(
        "over",
        [
            {"best_bid_price": "0"},
            {"best_ask_price": "0"},
            {"best_ask_price": "99.0"},  # crossed
            {"best_bid_price": None, "best_ask_price": None},
        ],
        ids=["no-bid", "no-ask", "crossed", "absent"],
    )
    def test_a_market_that_is_not_two_sided_quotes_nothing(self, over: dict) -> None:
        assert LighterMarketStats.bid_ask(_row("BIRB", **over)) == (0.0, 0.0)


class TestSnapshotCache:
    class _Stats(LighterMarketStats):
        def __init__(self, rows: dict[str, dict] | None = None) -> None:
            super().__init__()
            self.reads = 0
            self._canned = rows

        async def _read(self) -> dict[str, dict]:
            self.reads += 1
            if self._canned is None:
                raise RuntimeError("socket down")
            return self._canned

    @pytest.mark.asyncio
    async def test_one_read_serves_the_whole_cycle(self) -> None:
        """Funding, prices and liquidity are collected separately and all want the same frame."""
        stats = self._Stats({"ETHUSDT": _row("ETH")})

        first = await stats.snapshot()
        second = await stats.snapshot()

        assert stats.reads == 1
        assert first == second

    @pytest.mark.asyncio
    async def test_a_failed_read_raises_rather_than_reading_empty(self) -> None:
        """An empty dict here would publish lighter as a venue with no markets; the caller decides how
        to degrade.
        """
        stats = self._Stats(None)

        with pytest.raises(RuntimeError):
            await stats.snapshot()

    @pytest.mark.asyncio
    async def test_a_failed_read_does_not_poison_the_cache(self) -> None:
        stats = self._Stats({"ETHUSDT": _row("ETH")})
        await stats.snapshot()
        stats._canned = None
        stats._read_at = 0.0  # force a re-read

        with pytest.raises(RuntimeError):
            await stats.snapshot()
        assert stats._rows == {"ETHUSDT": _row("ETH")}


class _FakeMsg:
    def __init__(self, payload: object, kind: object = aiohttp.WSMsgType.TEXT) -> None:
        self.type = kind
        self.data = json.dumps(payload)


class _FakeWs:
    """Replays a scripted frame sequence and records the subscribe."""

    def __init__(self, frames: list[_FakeMsg]) -> None:
        self._frames = list(frames)
        self.subscribed: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        self.subscribed.append(payload)

    async def receive(self) -> _FakeMsg:
        return self._frames.pop(0)

    async def __aenter__(self) -> _FakeWs:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, ws: _FakeWs) -> None:
        self._ws = ws

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def ws_connect(self, url: str, **kw: object) -> _FakeWs:
        return self._ws


def _with_ws(monkeypatch: pytest.MonkeyPatch, frames: list[_FakeMsg]) -> _FakeWs:
    ws = _FakeWs(frames)
    monkeypatch.setattr(lighter_stats.aiohttp, "ClientSession", lambda: _FakeSession(ws))
    return ws


class TestRead:
    @pytest.mark.asyncio
    async def test_subscribes_once_and_keys_by_canonical_symbol(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ws = _with_ws(
            monkeypatch,
            [
                _FakeMsg({"type": "connected"}),
                _FakeMsg(
                    {
                        "type": "subscribed/market_stats",
                        "market_stats": {"0": _row("ETH"), "1": _row("BTC")},
                    }
                ),
            ],
        )

        rows = await LighterMarketStats().snapshot()

        assert ws.subscribed == [{"type": "subscribe", "channel": "market_stats/all"}]
        assert sorted(rows) == ["BTCUSDT", "ETHUSDT"]

    @pytest.mark.asyncio
    async def test_ignores_frames_that_carry_no_stats(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _with_ws(
            monkeypatch,
            [
                _FakeMsg({"type": "ping"}),
                _FakeMsg({"type": "subscribed/market_stats", "market_stats": "not-a-dict"}),
                _FakeMsg({"type": "update/market_stats", "market_stats": {"0": _row("ETH")}}),
            ],
        )

        assert sorted(await LighterMarketStats().snapshot()) == ["ETHUSDT"]

    @pytest.mark.asyncio
    async def test_a_closed_socket_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Silence here would publish lighter as a venue with no markets."""
        _with_ws(monkeypatch, [_FakeMsg({}, kind=aiohttp.WSMsgType.CLOSED)])

        with pytest.raises(RuntimeError, match="closed"):
            await LighterMarketStats().snapshot()

    @pytest.mark.asyncio
    async def test_an_empty_frame_is_not_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Caching nothing for 30s would blind the next cycle too."""
        stats = LighterMarketStats()
        _with_ws(monkeypatch, [_FakeMsg({"type": "subscribed/market_stats", "market_stats": {}})])

        assert await stats.snapshot() == {}
        assert stats._rows == {}

    def test_a_non_numeric_quote_reads_as_no_quote(self) -> None:
        assert LighterMarketStats.bid_ask(_row("ETH", best_bid_price="null")) == (0.0, 0.0)
