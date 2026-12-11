"""The OI-cap guard: capped-on-HL reads as not-tradable, and only there."""

from __future__ import annotations

from typing import Any

import pytest

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.hyperliquid import oi_cap as mod
from bot.infrastructure.exchanges.hyperliquid.oi_cap import HyperliquidOiCapGuard


_LIVE_CAPPED = ["CANTO", "FTM", "JELLY", "LOOM", "RLB", "ZEREBRO"]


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


def _wire(monkeypatch: pytest.MonkeyPatch, payload: Any, *, raises: bool = False) -> list[int]:
    calls: list[int] = []

    class _Resp:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self, content_type=None):
            if raises:
                raise RuntimeError("venue down")
            return payload

    class _Session:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def post(self, url, json=None, timeout=None):
            calls.append(1)
            if raises:
                raise RuntimeError("venue down")
            return _Resp()

    monkeypatch.setattr(mod.aiohttp, "ClientSession", _Session)
    return calls


class TestTheVeto:
    @pytest.mark.asyncio
    async def test_a_capped_asset_is_still_listed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The veto is the ENTRY answer only - the market list is untouched."""
        _wire(monkeypatch, _LIVE_CAPPED)
        guard = HyperliquidOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol("CANTOUSDT"), Exchange("hyperliquid"))
        assert guard.is_listed(Symbol("CANTOUSDT"), Exchange("hyperliquid"))

    @pytest.mark.asyncio
    async def test_a_capped_asset_is_not_tradable_on_hyperliquid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, _LIVE_CAPPED)
        guard = HyperliquidOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol("CANTOUSDT"), Exchange("hyperliquid"))
        assert guard.is_tradable(Symbol("BTCUSDT"), Exchange("hyperliquid"))

    @pytest.mark.asyncio
    async def test_the_same_symbol_stays_tradable_elsewhere(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The cap is hyperliquid's fact; a CANTO listing on another venue is untouched."""
        _wire(monkeypatch, _LIVE_CAPPED)
        guard = HyperliquidOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert guard.is_tradable(Symbol("CANTOUSDT"), Exchange("binance"))

    @pytest.mark.asyncio
    async def test_a_fetch_error_keeps_the_last_known_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Emptying on error would un-block capped assets and resurrect the doomed round trip;
        stale-over-empty is the deliberate choice.
        """
        _wire(monkeypatch, _LIVE_CAPPED)
        guard = HyperliquidOiCapGuard(_Base())
        await guard.maybe_refresh()

        _wire(monkeypatch, None, raises=True)
        guard._fetched_at = None  # force the TTL over (uptime-proof: 0.0 only worked on hosts up longer than the TTL)
        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol("CANTOUSDT"), Exchange("hyperliquid"))

    @pytest.mark.asyncio
    async def test_never_fetched_blocks_nothing(self) -> None:
        """Before the first successful read the guard is a no-op - the exact behaviour the bot had
        before it existed.
        """
        guard = HyperliquidOiCapGuard(_Base())

        assert guard.is_tradable(Symbol("CANTOUSDT"), Exchange("hyperliquid"))

    @pytest.mark.asyncio
    async def test_the_ttl_spares_the_venue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _wire(monkeypatch, _LIVE_CAPPED)
        guard = HyperliquidOiCapGuard(_Base())

        await guard.maybe_refresh()
        await guard.maybe_refresh()

        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_the_base_checker_still_refreshes_every_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, _LIVE_CAPPED)
        base = _Base()
        guard = HyperliquidOiCapGuard(base)

        await guard.maybe_refresh()
        await guard.maybe_refresh()

        assert base.refreshed == 2

    @pytest.mark.asyncio
    async def test_lifecycle_methods_pass_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, _LIVE_CAPPED)
        base = _Base()
        guard = HyperliquidOiCapGuard(base)

        await guard.load(Exchange("hyperliquid"), client=object())

        assert base.loaded == Exchange("hyperliquid")

    @pytest.mark.asyncio
    async def test_an_unchanged_set_is_not_re_announced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The update log fires on change; a steady set stays quiet."""
        _wire(monkeypatch, _LIVE_CAPPED)
        guard = HyperliquidOiCapGuard(_Base())
        await guard.maybe_refresh()

        guard._fetched_at = None
        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol("CANTOUSDT"), Exchange("hyperliquid"))

    @pytest.mark.asyncio
    async def test_an_unexpected_shape_changes_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, _LIVE_CAPPED)
        guard = HyperliquidOiCapGuard(_Base())
        await guard.maybe_refresh()

        _wire(monkeypatch, {"unexpected": "dict"})
        guard._fetched_at = None
        await guard.maybe_refresh()

        assert not guard.is_tradable(Symbol("CANTOUSDT"), Exchange("hyperliquid"))


class TestFirstRefreshOnFreshHost:
    @pytest.mark.asyncio
    async def test_first_refresh_fires_even_when_monotonic_is_young(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls = _wire(monkeypatch, _LIVE_CAPPED)
        monkeypatch.setattr(mod.time, "monotonic", lambda: 1.0)
        guard = HyperliquidOiCapGuard(_Base())

        await guard.maybe_refresh()

        assert calls, "fresh guard must fetch on its very first maybe_refresh"
        assert not guard.is_tradable(Symbol("CANTOUSDT"), Exchange("hyperliquid"))
