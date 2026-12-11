"""Tests for the edgeX native public-data adapter (``EdgexPublicClient``) and its use through
``CcxtPublicQuoteSource``.
"""

from __future__ import annotations

from typing import Any

import pytest

import bot.infrastructure.exchanges.edgex.market_client as mc
from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.exchanges.edgex import EdgexPublicClient


class _FakeResp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def __aenter__(self) -> _FakeResp:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def json(self) -> Any:
        return self._payload


class _FakeSession:
    def __init__(self, routes: dict[str, Any]) -> None:
        self._routes = routes
        self.urls: list[str] = []
        self.closed = False

    def get(self, url: str) -> _FakeResp:
        self.urls.append(url)
        for needle, payload in self._routes.items():
            if needle in url:
                return _FakeResp(payload)
        raise AssertionError(f"unexpected URL: {url}")  # pragma: no cover - test guard

    async def close(self) -> None:
        self.closed = True


_META = {
    "data": {
        "contractList": [
            {
                "contractId": "1",
                "contractName": "BTCUSD",
                "enableTrade": True,
                "isStock": False,
                "tickSize": "0.1",
                "stepSize": "0.001",
                "minOrderSize": "0.003",
            },
            # ETH with no tick/step/min -> precision fields parse to None.
            {"contractId": "2", "contractName": "ETHUSD", "enableTrade": True, "isStock": False},
            {"contractId": "9", "contractName": "SPYUSD", "enableTrade": True, "isStock": True},  # stock -> dropped
            {"contractId": "8", "contractName": "OFFUSD", "enableTrade": False, "isStock": False},  # untradable
            {"contractId": "7", "contractName": "WEIRD", "enableTrade": True, "isStock": False},  # non-USD -> dropped
            {"contractName": "NOIDUSD", "enableTrade": True, "isStock": False},  # no id -> dropped
        ]
    }
}

_DEPTH = {
    "data": [
        {"contractId": "1", "bids": [{"price": "69999", "size": "1.5"}], "asks": [{"price": "70001", "size": "2.5"}]}
    ]
}


def _client(routes: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> tuple[EdgexPublicClient, _FakeSession]:
    fake = _FakeSession(routes)
    monkeypatch.setattr(mc.aiohttp, "ClientSession", lambda: fake)
    return EdgexPublicClient(), fake


@pytest.mark.asyncio
async def test_load_markets_filters_and_caches_contract_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client({"/meta/getMetaData": _META}, monkeypatch)

    markets = await client.load_markets()

    # stock / untradable / non-USD / no-id all dropped; BTC + ETH survive.
    assert set(markets) == {"BTC/USDC:USDC", "ETH/USDC:USDC"}
    btc = markets["BTC/USDC:USDC"]
    assert btc["active"] and btc["contract"] and btc["contractSize"] == 1
    assert btc["precision"] == {"amount": 0.001, "price": 0.1}
    assert btc["limits"]["amount"]["min"] == 0.003
    # ETH has no tick/step/min -> precision fields parse to None.
    assert markets["ETH/USDC:USDC"]["precision"] == {"amount": None, "price": None}
    assert client.markets is markets
    assert client._contract_id == {"BTC/USDC:USDC": "1", "ETH/USDC:USDC": "2"}


@pytest.mark.asyncio
async def test_fetch_order_book_lazy_loads_meta_and_maps_contract_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # No prior load_markets - fetch_order_book must lazily resolve the contractId.
    client, fake = _client({"/meta/getMetaData": _META, "/quote/getDepth": _DEPTH}, monkeypatch)

    ob = await client.fetch_order_book("BTC/USDC:USDC")

    assert any("/meta/getMetaData" in u for u in fake.urls)  # lazy metadata load
    assert any("contractId=1" in u for u in fake.urls)  # resolved id in depth URL
    assert ob["bids"][0] == [69999.0, 1.5]
    assert ob["asks"][0] == [70001.0, 2.5]


@pytest.mark.asyncio
async def test_fetch_order_book_unknown_symbol_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client({"/meta/getMetaData": _META}, monkeypatch)
    ob = await client.fetch_order_book("NOPE/USDC:USDC")
    assert ob["bids"] == [] and ob["asks"] == []


@pytest.mark.asyncio
async def test_fetch_order_book_reuses_cached_contract_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    client, fake = _client({"/meta/getMetaData": _META, "/quote/getDepth": _DEPTH}, monkeypatch)
    await client.load_markets()
    await client.fetch_order_book("BTC/USDC:USDC")  # _contract_id already populated -> no 2nd meta call
    assert fake.urls.count(f"{mc._BASE_URL}/meta/getMetaData") == 1


@pytest.mark.asyncio
async def test_fetch_order_book_empty_book(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client({"/meta/getMetaData": _META, "/quote/getDepth": {"data": []}}, monkeypatch)
    ob = await client.fetch_order_book("BTC/USDC:USDC")
    assert ob["bids"] == [] and ob["asks"] == []


@pytest.mark.asyncio
async def test_fetch_trades_empty_and_close(monkeypatch: pytest.MonkeyPatch) -> None:
    client, fake = _client({"/meta/getMetaData": _META}, monkeypatch)
    assert await client.fetch_trades("BTCUSDT") == []
    await client.close()  # no session yet -> no-op
    await client.load_markets()
    await client.close()
    assert fake.closed is True


@pytest.mark.asyncio
async def test_quote_source_uses_native_client_for_edgex(monkeypatch: pytest.MonkeyPatch) -> None:
    from bot.infrastructure.exchanges.ccxt_public_quote_source import CcxtPublicQuoteSource

    _client({"/meta/getMetaData": _META, "/quote/getDepth": _DEPTH}, monkeypatch)  # patches aiohttp
    qs = CcxtPublicQuoteSource("edgex")
    quote = await qs.get_quote(Symbol("BTCUSDT"))

    assert isinstance(qs._client, EdgexPublicClient)
    assert float(quote.bid.value) == 69999.0
    assert float(quote.ask.value) == 70001.0
    await qs.close()
