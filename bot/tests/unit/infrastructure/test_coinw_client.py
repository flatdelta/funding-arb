"""CoinW's ccxt-shaped public client - the seams that assume ccxt use this."""

from __future__ import annotations

from typing import Any

import pytest

from bot.infrastructure.exchanges.coinw.market_client import (
    CoinwPublicClient,
    _base_for,
    _ccxt_symbol_for,
    _to_float_or_none,
)


_INSTRUMENTS = {
    "code": 0,
    "data": [
        {
            "name": "BTC",
            "base": "btc",
            "quote": "usdt",
            "status": "online",
            "oneLotSize": 0.001,
            "minSize": 1,
            "oneMaxPosition": 5000,
            "minLeverage": 1,
            "maxLeverage": 125,
        },
        {"name": "DEAD", "base": "dead", "quote": "usdt", "status": "offline"},
        {"base": "nameless", "quote": "usdt", "status": "online"},
    ],
}

_DEPTH = {
    "code": 0,
    "data": {
        "bids": [{"p": 62800.0, "m": 2.0}, {"p": None, "m": 1.0}],
        "asks": [{"p": 62810.0, "m": 3.0}],
        "t": 1785600000000,
    },
}


def _client(routes: dict[str, Any]) -> tuple[CoinwPublicClient, list[str]]:
    urls: list[str] = []
    client = CoinwPublicClient()

    async def _get_json(path: str) -> Any:
        urls.append(path)
        for needle, payload in routes.items():
            if needle in path:
                return payload
        raise AssertionError(f"unexpected path: {path}")  # pragma: no cover - guard

    client._get_json = _get_json  # type: ignore[method-assign]
    return client, urls


@pytest.mark.asyncio
async def test_markets_are_keyed_by_the_ccxt_shaped_symbol() -> None:
    client, _ = _client({"instruments": _INSTRUMENTS})

    markets = await client.load_markets()

    assert "BTC/USDT:USDT" in markets
    assert markets["BTC/USDT:USDT"]["base"] == "BTC"
    assert markets["BTC/USDT:USDT"]["swap"] is True


@pytest.mark.asyncio
async def test_an_offline_contract_is_marked_inactive_not_dropped() -> None:
    # Tradability reads `active`; dropping the row would look like a delisting
    # to the leg monitor instead of a closed market.
    client, _ = _client({"instruments": _INSTRUMENTS})

    markets = await client.load_markets()

    assert markets["DEAD/USDT:USDT"]["active"] is False
    assert markets["BTC/USDT:USDT"]["active"] is True


@pytest.mark.asyncio
async def test_a_contract_without_a_name_is_skipped() -> None:
    client, _ = _client({"instruments": _INSTRUMENTS})

    markets = await client.load_markets()

    assert len(markets) == 2


@pytest.mark.asyncio
async def test_lot_size_and_limits_reach_the_symbol_filters() -> None:
    client, _ = _client({"instruments": _INSTRUMENTS})

    market = (await client.load_markets())["BTC/USDT:USDT"]

    assert market["precision"]["amount"] == pytest.approx(0.001)
    assert market["limits"]["amount"]["min"] == pytest.approx(1.0)
    assert market["limits"]["leverage"]["max"] == pytest.approx(125.0)


@pytest.mark.asyncio
async def test_markets_is_exposed_the_way_ccxt_exposes_it() -> None:
    # CcxtTradabilityChecker sets this to None and reads it back.
    client, _ = _client({"instruments": _INSTRUMENTS})
    assert client.markets is None

    await client.load_markets()

    assert client.markets is not None and "BTC/USDT:USDT" in client.markets


@pytest.mark.asyncio
async def test_the_book_is_requested_by_the_base_the_venue_understands() -> None:
    client, urls = _client({"depth": _DEPTH})

    await client.fetch_order_book("BTC/USDT:USDT")

    assert urls == ["/v1/perpumPublic/depth?base=btc"]


@pytest.mark.asyncio
async def test_the_book_comes_back_in_ccxt_shape() -> None:
    client, _ = _client({"depth": _DEPTH})

    book = await client.fetch_order_book("BTC/USDT:USDT")

    assert book["bids"][0] == [62800.0, 2.0]
    assert book["asks"][0] == [62810.0, 3.0]


@pytest.mark.asyncio
async def test_a_level_missing_a_price_is_dropped_not_zeroed() -> None:
    # A zero price would sail through the quote path and poison the basis.
    client, _ = _client({"depth": _DEPTH})

    book = await client.fetch_order_book("BTC/USDT:USDT")

    assert len(book["bids"]) == 1


@pytest.mark.asyncio
async def test_an_empty_book_is_returned_empty_rather_than_raising() -> None:
    client, _ = _client({"depth": {"code": 0, "data": {}}})

    book = await client.fetch_order_book("BTC/USDT:USDT")

    assert book["bids"] == [] and book["asks"] == []


def test_symbol_translation_round_trips() -> None:
    assert _ccxt_symbol_for("BTC") == "BTC/USDT:USDT"
    assert _base_for("BTC/USDT:USDT") == "btc"


def test_to_float_tolerates_the_venues_junk() -> None:
    assert _to_float_or_none("1.5") == 1.5
    assert _to_float_or_none(None) is None
    assert _to_float_or_none("abc") is None


@pytest.mark.asyncio
async def test_close_is_safe_before_any_request() -> None:
    assert await CoinwPublicClient().close() is None


@pytest.mark.asyncio
async def test_the_real_transport_builds_and_releases_its_session() -> None:
    # Exercises _get_json's session bootstrap and close() through a stubbed
    # aiohttp session, without touching the network.
    from unittest.mock import AsyncMock, MagicMock

    import bot.infrastructure.exchanges.coinw.market_client as mod

    class _Resp:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self, content_type=None):
            return _INSTRUMENTS

    session = MagicMock()
    session.get = MagicMock(return_value=_Resp())
    session.close = AsyncMock()

    client = CoinwPublicClient()
    original = mod.aiohttp.ClientSession
    mod.aiohttp.ClientSession = MagicMock(return_value=session)  # type: ignore[assignment]
    try:
        markets = await client.load_markets()
        assert "BTC/USDT:USDT" in markets
        await client.close()
    finally:
        mod.aiohttp.ClientSession = original  # type: ignore[assignment]

    session.close.assert_awaited_once()
    assert client._session is None


@pytest.mark.asyncio
async def test_the_session_is_built_once_and_reused() -> None:
    from unittest.mock import AsyncMock, MagicMock

    import bot.infrastructure.exchanges.coinw.market_client as mod

    class _Resp:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self, content_type=None):
            return _INSTRUMENTS

    session = MagicMock()
    session.get = MagicMock(return_value=_Resp())
    session.close = AsyncMock()
    factory = MagicMock(return_value=session)

    client = CoinwPublicClient()
    original = mod.aiohttp.ClientSession
    mod.aiohttp.ClientSession = factory  # type: ignore[assignment]
    try:
        await client.load_markets()
        await client.load_markets()
    finally:
        mod.aiohttp.ClientSession = original  # type: ignore[assignment]
        await client.close()

    assert factory.call_count == 1
