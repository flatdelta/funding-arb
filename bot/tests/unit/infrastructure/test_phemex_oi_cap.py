"""The phemex OI-cap guard: reduce-only reads as not-tradable, and only there."""

from __future__ import annotations

from typing import Any

import pytest

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.phemex import oi_cap as mod
from bot.infrastructure.exchanges.phemex.oi_cap import PhemexOiCapGuard


# symbol -> (maxOI in USD, open interest in TOKENS, mark price)
_LIVE = {
    # these four are over the ceiling, so the venue refuses to open
    "ZBTUSDT": (1_000_000, 13_870_996, 0.1028),  # x1.43
    "XPDUSDT": (2_000_000, 1_510, 1391.09),  # x1.05 - tightest refusal seen
    "TSLAUSDT": (100_000, 2_714, 331.73),  # x9.00 on 0.03x the tokens
    "AVAAIUSDT": (50_000, 94_518_748, 0.008347),  # x15.78
    # these three are under it and open normally
    "TURTLEUSDT": (2_000_000, 36_623_764, 0.0465),  # x0.85 - tightest pass seen
    "ONTUSDT": (1_500_000, 30_605_626, 0.0388),  # x0.79 on 20x the tokens
    "API3USDT": (10_000_000, 3_613_216, 0.1972),  # x0.07
    # the sentinel that means no ceiling at all
    "NOTUSDT": (-1, 2_323_547_684, 0.0016),
}

_CAPPED = ("ZBTUSDT", "XPDUSDT", "TSLAUSDT", "AVAAIUSDT")
_OPEN = ("TURTLEUSDT", "ONTUSDT", "API3USDT", "NOTUSDT")


def _products() -> dict[str, Any]:
    return {"data": {"perpProductsV2": [{"symbol": s, "maxOI": v[0], "status": "Listed"} for s, v in _LIVE.items()]}}


def _tickers() -> dict[str, Any]:
    return {"result": [{"symbol": s, "openInterestRv": str(v[1]), "markRp": str(v[2])} for s, v in _LIVE.items()]}


class _Base:
    def __init__(self) -> None:
        self.refreshed = 0

    def is_tradable(self, symbol: Symbol, exchange: Exchange) -> bool:
        return True

    def is_listed(self, symbol: Symbol, exchange: Exchange) -> bool:
        return True

    async def maybe_refresh(self) -> None:
        self.refreshed += 1

    async def load(self, exchange: Exchange, client: Any) -> None:
        self.loaded = exchange


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    products: Any,
    tickers: Any,
    *,
    raises: bool = False,
) -> None:
    class _Resp:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        async def __aenter__(self) -> _Resp:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def json(self, content_type: Any = None) -> Any:
            return self._payload

    class _Session:
        def __init__(self, *a: object, **kw: object) -> None:
            pass

        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        def get(self, url: str) -> _Resp:
            if raises:
                raise RuntimeError("venue down")
            return _Resp(products if "products" in url else tickers)

    monkeypatch.setattr(mod.aiohttp, "ClientSession", _Session)


class TestTheVeto:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("symbol", _CAPPED)
    async def test_a_capped_symbol_is_still_listed(self, symbol: str, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, _products(), _tickers())
        guard = PhemexOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol(symbol), Exchange("phemex"))
        assert guard.is_listed(Symbol(symbol), Exchange("phemex"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("symbol", _CAPPED)
    async def test_a_capped_symbol_is_not_tradable(self, symbol: str, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, _products(), _tickers())
        guard = PhemexOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol(symbol), Exchange("phemex"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("symbol", _OPEN)
    async def test_an_uncapped_symbol_stays_tradable(self, symbol: str, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, _products(), _tickers())
        guard = PhemexOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert guard.is_tradable(Symbol(symbol), Exchange("phemex"))

    @pytest.mark.asyncio
    async def test_the_same_symbol_stays_tradable_elsewhere(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Reduce-only is phemex's fact; ZBT on aster is untouched - and aster is exactly where the
        long leg kept getting bought.
        """
        _wire(monkeypatch, _products(), _tickers())
        guard = PhemexOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert guard.is_tradable(Symbol("ZBTUSDT"), Exchange("aster"))


class TestFailureModes:
    @pytest.mark.asyncio
    async def test_a_fetch_error_keeps_the_last_known_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Emptying on error un-blocks capped symbols and resurrects the doomed round trip;
        stale-over-empty is the deliberate choice.
        """
        _wire(monkeypatch, _products(), _tickers())
        guard = PhemexOiCapGuard(_Base())
        await guard.maybe_refresh()

        _wire(monkeypatch, None, None, raises=True)
        guard._fetched_at = None
        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol("ZBTUSDT"), Exchange("phemex"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("products", [{"data": {}}, {"data": {"perpProductsV2": "nope"}}, "nope"])
    async def test_an_unreadable_product_list_keeps_the_last_set(
        self, products: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire(monkeypatch, _products(), _tickers())
        guard = PhemexOiCapGuard(_Base())
        await guard.maybe_refresh()

        _wire(monkeypatch, products, _tickers())
        guard._fetched_at = None
        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol("ZBTUSDT"), Exchange("phemex"))

    @pytest.mark.asyncio
    async def test_an_unreadable_ticker_payload_keeps_the_last_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, _products(), _tickers())
        guard = PhemexOiCapGuard(_Base())
        await guard.maybe_refresh()

        _wire(monkeypatch, _products(), {"result": "nope"})
        guard._fetched_at = None
        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol("ZBTUSDT"), Exchange("phemex"))

    @pytest.mark.asyncio
    async def test_garbage_numbers_do_not_capture_a_symbol(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A missing or non-numeric OI reads as zero, and zero notional is never at the cap - the guard
        must not block on absence.
        """
        tickers = {"result": [{"symbol": "ZBTUSDT", "openInterestRv": None, "markRp": "oops"}]}
        _wire(monkeypatch, _products(), tickers)
        guard = PhemexOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert guard.is_tradable(Symbol("ZBTUSDT"), Exchange("phemex"))

    @pytest.mark.asyncio
    async def test_rows_that_are_not_dicts_are_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(
            monkeypatch,
            {"data": {"perpProductsV2": ["junk", *_products()["data"]["perpProductsV2"]]}},
            {"result": ["junk", *_tickers()["result"]]},
        )
        guard = PhemexOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol("ZBTUSDT"), Exchange("phemex"))
        assert guard.is_tradable(Symbol("ONTUSDT"), Exchange("phemex"))


class TestPassThrough:
    @pytest.mark.asyncio
    async def test_never_fetched_blocks_nothing(self) -> None:
        """Before the first successful read the guard is a no-op - the exact behaviour the bot had
        before it existed.
        """
        guard = PhemexOiCapGuard(_Base())

        assert guard.is_tradable(Symbol("ZBTUSDT"), Exchange("phemex"))

    @pytest.mark.asyncio
    async def test_the_base_checker_still_decides_and_still_refreshes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, _products(), _tickers())
        base = _Base()
        guard = PhemexOiCapGuard(base)

        await guard.maybe_refresh()

        assert base.refreshed == 1
        base.is_tradable = lambda symbol, exchange: False  # type: ignore[assignment]
        assert not guard.is_tradable(Symbol("ONTUSDT"), Exchange("phemex"))

    @pytest.mark.asyncio
    async def test_lifecycle_methods_pass_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, _products(), _tickers())
        base = _Base()
        guard = PhemexOiCapGuard(base)

        await guard.load(Exchange("phemex"), object())

        assert base.loaded == Exchange("phemex")

    @pytest.mark.asyncio
    async def test_the_venue_is_read_once_per_ttl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Two bulk reads cover the whole book, so the cost is per TTL and not per candidate."""
        _wire(monkeypatch, _products(), _tickers())
        base = _Base()
        guard = PhemexOiCapGuard(base)

        await guard.maybe_refresh()
        fetched_at = guard._fetched_at
        await guard.maybe_refresh()

        assert guard._fetched_at == fetched_at  # no second fetch inside the TTL
        assert base.refreshed == 2  # but the base is asked every time


class TestFirstRefreshOnFreshHost:
    @pytest.mark.asyncio
    async def test_first_refresh_fires_even_when_monotonic_is_young(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Twin of the hyperliquid regression: `_fetched_at = 0.0` skipped the first refresh for the
        first TTL after host boot.
        """
        _wire(monkeypatch, _products(), _tickers())
        monkeypatch.setattr(mod.time, "monotonic", lambda: 1.0)
        guard = PhemexOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol(_CAPPED[0]), Exchange("phemex"))
