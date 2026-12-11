"""Tests for the Extended native public-data adapter (``ExtendedPublicClient``) and the no-ccxt-class
branch it unlocks in ``CcxtPublicQuoteSource``.
"""

from __future__ import annotations

from typing import Any

import pytest

import bot.infrastructure.exchanges.extended.market_client as mc
from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.exchanges.extended import ExtendedPublicClient


# fake aiohttp session (routes by URL path)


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
    """Returns a payload chosen by URL substring; records requested URLs."""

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


_MARKETS_PAYLOAD = {
    "status": "OK",
    "data": [
        {
            "name": "ENA-USD",
            "status": "ACTIVE",
            "tradingConfig": {
                "minOrderSize": "100",
                "minOrderSizeChange": "10",
                "minPriceChange": "0.00001",
            },
        },
        {
            "name": "BTC-USD",
            "status": "INACTIVE",  # -> active False
            "tradingConfig": {"minOrderSize": "0.001", "minOrderSizeChange": "0.001", "minPriceChange": "0.1"},
        },
        {"name": "", "tradingConfig": {}},  # no name -> skipped
        {"name": "NODASH", "tradingConfig": {}},  # no '-' -> skipped
    ],
}

_ORDERBOOK_PAYLOAD = {
    "status": "OK",
    "data": {
        "market": "ENA-USD",
        "bid": [{"qty": "114140", "price": "0.08647"}, {"qty": "28910", "price": "0.08646"}],
        "ask": [{"qty": "5000", "price": "0.08650"}],
    },
}


# load_markets


@pytest.mark.asyncio
async def test_load_markets_parses_unified_market_dicts(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeSession({"/info/markets": _MARKETS_PAYLOAD})
    monkeypatch.setattr(mc.aiohttp, "ClientSession", lambda: fake)
    client = ExtendedPublicClient()

    markets = await client.load_markets()
    assert client.markets is markets  # ccxt-style attribute mirror (after 1st call)

    # Second call reuses the existing session (exercises the not-None branch).
    await client.load_markets()
    assert fake.urls.count(f"{mc._BASE_URL}/info/markets") == 2

    # malformed rows dropped; ENA + BTC remain, keyed by ccxt-style symbol.
    assert set(markets) == {"ENA/USDC:USDC", "BTC/USDC:USDC"}

    ena = markets["ENA/USDC:USDC"]
    assert ena["active"] is True
    assert ena["contract"] is True and ena["swap"] is True and ena["contractSize"] == 1
    assert ena["base"] == "ENA" and ena["quote"] == "USDC" and ena["settle"] == "USDC"
    assert ena["precision"] == {"amount": 10.0, "price": 1e-05}
    assert ena["limits"]["amount"]["min"] == 100.0
    # INACTIVE status -> active False
    assert markets["BTC/USDC:USDC"]["active"] is False


@pytest.mark.asyncio
async def test_load_markets_handles_missing_data_and_trading_config(monkeypatch: pytest.MonkeyPatch) -> None:
    # `data` absent (raw list) and a market with no tradingConfig -> None fields.
    payload = [{"name": "SOL-USD", "status": "ACTIVE"}]
    fake = _FakeSession({"/info/markets": payload})
    monkeypatch.setattr(mc.aiohttp, "ClientSession", lambda: fake)
    client = ExtendedPublicClient()

    markets = await client.load_markets()

    sol = markets["SOL/USDC:USDC"]
    assert sol["precision"] == {"amount": None, "price": None}
    assert sol["limits"]["amount"]["min"] is None


# fetch_order_book


@pytest.mark.asyncio
async def test_fetch_order_book_maps_symbol_and_parses_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeSession({"/orderbook": _ORDERBOOK_PAYLOAD})
    monkeypatch.setattr(mc.aiohttp, "ClientSession", lambda: fake)
    client = ExtendedPublicClient()

    ob = await client.fetch_order_book("ENA/USDC:USDC", limit=1)

    # ccxt-style symbol -> native '-USD' in the request URL
    assert any("/info/markets/ENA-USD/orderbook" in u for u in fake.urls)
    assert ob["bids"][0] == [0.08647, 114140.0]
    assert ob["asks"][0] == [0.08650, 5000.0]
    assert ob["symbol"] == "ENA/USDC:USDC"


@pytest.mark.asyncio
async def test_fetch_order_book_empty_data(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeSession({"/orderbook": {"status": "OK", "data": None}})
    monkeypatch.setattr(mc.aiohttp, "ClientSession", lambda: fake)
    client = ExtendedPublicClient()

    ob = await client.fetch_order_book("ENA/USDC:USDC")

    assert ob["bids"] == [] and ob["asks"] == []


# trades / lifecycle


@pytest.mark.asyncio
async def test_fetch_trades_is_empty() -> None:
    client = ExtendedPublicClient()
    assert await client.fetch_trades(Symbol("ENAUSDT").value, since=0, limit=10) == []


@pytest.mark.asyncio
async def test_close_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeSession({"/info/markets": _MARKETS_PAYLOAD})
    monkeypatch.setattr(mc.aiohttp, "ClientSession", lambda: fake)
    client = ExtendedPublicClient()

    await client.close()  # no session yet -> no-op
    await client.load_markets()  # creates the session
    await client.close()  # closes it
    assert fake.closed is True
    await client.close()  # idempotent


# CcxtPublicQuoteSource no-ccxt-class branch


@pytest.mark.asyncio
async def test_quote_source_uses_native_client_for_extended(monkeypatch: pytest.MonkeyPatch) -> None:
    """CcxtPublicQuoteSource must route Extended (no ccxt class) through the profile's
    make_metadata_client and quote off the order book.
    """
    from bot.infrastructure.exchanges.ccxt_public_quote_source import CcxtPublicQuoteSource

    fake = _FakeSession({"/orderbook": _ORDERBOOK_PAYLOAD, "/info/markets": _MARKETS_PAYLOAD})
    monkeypatch.setattr(mc.aiohttp, "ClientSession", lambda: fake)

    qs = CcxtPublicQuoteSource("extended")
    quote = await qs.get_quote(Symbol("ENAUSDT"))

    assert isinstance(qs._client, ExtendedPublicClient)  # routed via make_metadata_client
    assert float(quote.bid.value) == 0.08647
    assert float(quote.ask.value) == 0.08650
    await qs.close()
