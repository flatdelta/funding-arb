"""An error reply is a failed read, not an empty book."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest


_TS = datetime(2026, 8, 10, tzinfo=UTC)


class TestCoinw:
    def _src(self, depth_payload: object):
        from data_daemon.infrastructure.exchanges.coinw_source import CoinwSource

        src = CoinwSource()
        src._contracts = {"BTCUSDT": ("BTC/USDT", "btc")}
        src._get = AsyncMock(return_value=depth_payload)  # type: ignore[method-assign]
        return src

    @pytest.mark.asyncio
    async def test_data_null_is_a_failed_read(self) -> None:
        """The exact throttle shape that produced the 185 false rows."""
        src = self._src({"code": 0, "data": None})

        assert await src.fetch_orderbook_depth("BTCUSDT", _TS) is None

    @pytest.mark.asyncio
    async def test_a_dict_without_book_keys_is_a_failed_read(self) -> None:
        src = self._src({"code": 904, "data": {"msg": "verification failed"}})

        assert await src.fetch_orderbook_depth("BTCUSDT", _TS) is None

    @pytest.mark.asyncio
    async def test_bare_arrays_are_still_a_measurement(self) -> None:
        src = self._src({"code": 0, "data": {"bids": [], "asks": []}})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert rec is not None
        assert (rec.depth_usd, rec.depth_basis) == (0.0, "book")


class TestDydx:
    def _src(self, payload: object):
        from data_daemon.infrastructure.exchanges.dydx_source import DydxSource

        src = DydxSource()

        class _Resp:
            async def json(self):
                return payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

        class _Session:
            def get(self, url: str):
                return _Resp()

        src._session = _Session()  # type: ignore[assignment]
        return src

    @pytest.mark.asyncio
    async def test_an_errors_body_is_a_failed_read(self) -> None:
        """The indexer's error reply is a dict too."""
        src = self._src({"errors": [{"msg": "market not found"}]})

        assert await src.fetch_orderbook_depth("BTCUSDT", _TS) is None

    @pytest.mark.asyncio
    async def test_bare_arrays_are_still_a_measurement(self) -> None:
        src = self._src({"bids": [], "asks": []})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert rec is not None
        assert (rec.depth_usd, rec.depth_basis) == (0.0, "book")


class TestHyperliquid:
    def _src(self, payload: object):
        from data_daemon.infrastructure.exchanges.hyperliquid_source import HyperliquidSource

        src = HyperliquidSource()
        src._post = AsyncMock(return_value=payload)  # type: ignore[method-assign]
        return src

    @pytest.mark.asyncio
    async def test_a_dict_without_levels_is_a_failed_read(self) -> None:
        src = self._src({"error": "unknown coin"})

        assert await src.fetch_orderbook_depth("BTCUSDT", _TS) is None

    @pytest.mark.asyncio
    async def test_bare_levels_are_still_a_measurement(self) -> None:
        src = self._src({"levels": [[], []]})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert rec is not None
        assert (rec.depth_usd, rec.depth_basis) == (0.0, "book")


class TestApexSweep:
    @pytest.mark.asyncio
    async def test_a_data_dict_without_b_or_a_is_a_failed_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import data_daemon.infrastructure.exchanges.apex_books as mod

        class _Resp:
            status = 200

            async def json(self, content_type: object = None):
                return {"data": {"code": "429", "msg": "rate limited"}}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

        class _Session:
            def get(self, *a: object, **kw: object):
                return _Resp()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

        monkeypatch.setattr(mod.aiohttp, "ClientSession", _Session)

        books = await mod.ApexBookSweep().snapshot(["BTCUSDT"])

        assert books == {}


class TestEdgex:
    @pytest.mark.asyncio
    async def test_a_silent_socket_is_a_failed_read(self) -> None:
        """The subscription is acknowledged but no depth frame ever arrives - silence is not an empty
        book.
        """
        from data_daemon.infrastructure.exchanges.edgex_source import EdgexSource

        src = EdgexSource()
        src._symbol_to_id = {"LABUSDT": "30000081"}
        src._subscribe_once = AsyncMock(return_value={"depth.30000081.15": []})  # type: ignore[method-assign]

        assert await src.fetch_orderbook_depth("LABUSDT", _TS) is None
        # The guard, not the unknown-symbol early-out, produced the None.
        src._subscribe_once.assert_awaited_once()


class TestExtended:
    def _src(self, data: object):
        return self._src_payload({"data": data})

    def _src_payload(self, payload: object):
        from data_daemon.infrastructure.exchanges.extended_source import ExtendedSource

        src = ExtendedSource()

        class _Resp:
            async def json(self):
                return payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

        class _Session:
            def get(self, url: str):
                return _Resp()

        src._session = _Session()  # type: ignore[assignment]
        src._market_names = {"ARCUSDT": "ARC-USD"}
        return src

    @pytest.mark.asyncio
    async def test_a_dict_without_bid_or_ask_is_a_failed_read(self) -> None:
        src = self._src({"error": {"code": 1101}})

        assert await src.fetch_orderbook_depth("ARCUSDT", _TS) is None

    @pytest.mark.asyncio
    async def test_the_bulk_sweep_files_an_error_body_as_unread(self) -> None:
        from unittest.mock import AsyncMock as _AsyncMock

        src = self._src({"error": {"code": 1101}})
        src._perp_stats = _AsyncMock(  # type: ignore[method-assign]
            return_value=[("ARC-USD", {"openInterest": "500"})]
        )

        assert await src.fetch_liquidity(_TS) == []

    @pytest.mark.asyncio
    async def test_bare_arrays_are_still_a_measurement(self) -> None:
        src = self._src({"bid": [], "ask": []})

        rec = await src.fetch_orderbook_depth("ARCUSDT", _TS)

        assert rec is not None
        assert (rec.depth_usd, rec.depth_basis) == (0.0, "book")

    @pytest.mark.asyncio
    async def test_an_ok_reply_with_no_data_key_is_an_empty_book(self) -> None:
        src = self._src_payload({"status": "OK"})

        rec = await src.fetch_orderbook_depth("ARCUSDT", _TS)

        assert rec is not None
        assert (rec.depth_usd, rec.depth_basis, rec.bid_ask_pct) == (0.0, "book", 0.0)

    @pytest.mark.asyncio
    async def test_a_null_data_is_still_a_failed_read(self) -> None:
        """The clause above must not re-open the coinw hole."""
        src = self._src_payload({"status": "OK", "data": None})

        assert await src.fetch_orderbook_depth("ARCUSDT", _TS) is None

    @pytest.mark.asyncio
    async def test_a_no_data_reply_that_is_not_ok_is_a_failed_read(self) -> None:
        src = self._src_payload({"status": "ERROR"})

        assert await src.fetch_orderbook_depth("ARCUSDT", _TS) is None

    @pytest.mark.asyncio
    async def test_a_body_that_is_not_a_dict_is_a_failed_read(self) -> None:
        """A bare list is not an answer about a book - and it is what a proxy or gateway error page
        deserialises to.
        """
        src = self._src_payload(["gateway timeout"])

        assert await src.fetch_orderbook_depth("ARCUSDT", _TS) is None

    @pytest.mark.asyncio
    async def test_the_bulk_sweep_measures_an_ok_reply_with_no_data(self) -> None:
        from unittest.mock import AsyncMock as _AsyncMock

        src = self._src_payload({"status": "OK"})
        src._perp_stats = _AsyncMock(  # type: ignore[method-assign]
            return_value=[("ARC-USD", {"openInterest": "500"})]
        )

        (rec,) = await src.fetch_liquidity(_TS)

        assert (rec.depth_usd, rec.depth_basis) == (0.0, "book")
        assert rec.oi_usd == pytest.approx(500)
