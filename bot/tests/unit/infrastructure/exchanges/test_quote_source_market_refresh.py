"""A quote source must not be blind to symbols listed after it booted."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.value_objects.symbol import Symbol
from bot.infrastructure.exchanges.ccxt_public_quote_source import (
    _MARKETS_RELOAD_TTL_SEC,
    CcxtPublicQuoteSource,
)


class BadSymbol(Exception):  # noqa: N818 - the name is the contract
    """Named to match ccxt's class - the code matches on the name so it does not have to import ccxt to
    recognise it.
    """


class _Client:
    """Knows ONGUSDT only after its markets are reloaded."""

    def __init__(self, *, knows: bool = False, reload_raises: bool = False) -> None:
        self._knows = knows
        self._reload_raises = reload_raises
        self.reloads = 0
        self.ticker_calls = 0

    async def load_markets(self, reload: bool = False) -> dict:
        self.reloads += 1
        if self._reload_raises:
            raise ConnectionError("venue unreachable")
        self._knows = True
        return {}

    async def fetch_ticker(self, ccxt_symbol: str) -> dict:
        self.ticker_calls += 1
        if not self._knows:
            raise BadSymbol(f"aster does not have market symbol {ccxt_symbol}")
        return {"bid": 0.19, "ask": 0.20, "bidVolume": 100, "askVolume": 100}

    async def fetch_order_book(self, ccxt_symbol: str, limit: int = 1) -> dict:
        # aster quotes from the book, not the ticker (ticker_has_bbo=False).
        self.ticker_calls += 1
        if not self._knows:
            raise BadSymbol(f"aster does not have market symbol {ccxt_symbol}")
        return {"bids": [[0.19, 100]], "asks": [[0.20, 100]]}


def _source(client: _Client) -> CcxtPublicQuoteSource:
    src = CcxtPublicQuoteSource("aster")
    src._client = client
    return src


@pytest.mark.asyncio
async def test_a_newly_listed_symbol_is_quoted_after_one_reload() -> None:
    client = _Client(knows=False)

    quote = await _source(client).get_quote(Symbol("ONGUSDT"))

    assert quote.bid.value == Decimal("0.19")
    assert client.reloads == 1
    assert client.ticker_calls == 2  # failed, reloaded, succeeded


@pytest.mark.asyncio
async def test_a_known_symbol_never_triggers_a_reload() -> None:
    client = _Client(knows=True)

    await _source(client).get_quote(Symbol("BTCUSDT"))

    assert client.reloads == 0


@pytest.mark.asyncio
async def test_a_genuinely_absent_symbol_still_raises() -> None:
    """A delisting raises BadSymbol too."""

    class _NeverKnows(_Client):
        async def load_markets(self, reload: bool = False) -> dict:
            self.reloads += 1
            return {}

    client = _NeverKnows(knows=False)

    with pytest.raises(BadSymbol):
        await _source(client).get_quote(Symbol("GONEUSDT"))

    assert client.reloads == 1


@pytest.mark.asyncio
async def test_reloads_are_rate_limited() -> None:

    class _NeverKnows(_Client):
        async def load_markets(self, reload: bool = False) -> dict:
            self.reloads += 1
            return {}

    client = _NeverKnows(knows=False)
    src = _source(client)

    for _ in range(4):
        with pytest.raises(BadSymbol):
            await src.get_quote(Symbol("GONEUSDT"))

    assert client.reloads == 1


@pytest.mark.asyncio
async def test_the_ttl_lets_a_later_listing_through(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client(knows=False)
    src = _source(client)
    src._markets_loaded_at = 0.0

    monkeypatch.setattr(
        "bot.infrastructure.exchanges.ccxt_public_quote_source.time.monotonic",
        lambda: _MARKETS_RELOAD_TTL_SEC + 1,
    )

    await src.get_quote(Symbol("ONGUSDT"))

    assert client.reloads == 1


@pytest.mark.asyncio
async def test_a_failed_reload_surfaces_the_original_error() -> None:
    client = _Client(knows=False, reload_raises=True)

    with pytest.raises(BadSymbol):
        await _source(client).get_quote(Symbol("ONGUSDT"))


@pytest.mark.asyncio
async def test_a_non_symbol_error_is_not_retried() -> None:
    class _Broken(_Client):
        async def fetch_order_book(self, ccxt_symbol: str, limit: int = 1) -> dict:
            self.ticker_calls += 1
            raise TimeoutError("network")

    client = _Broken()

    with pytest.raises(TimeoutError):
        await _source(client).get_quote(Symbol("ONGUSDT"))

    assert client.reloads == 0
    assert client.ticker_calls == 1


@pytest.mark.asyncio
async def test_a_client_without_load_markets_just_raises() -> None:
    class _Native:
        async def fetch_order_book(self, ccxt_symbol: str, limit: int = 1) -> dict:
            raise BadSymbol("no such market")

    with pytest.raises(BadSymbol):
        await _source(_Native()).get_quote(Symbol("ONGUSDT"))  # type: ignore[arg-type]
