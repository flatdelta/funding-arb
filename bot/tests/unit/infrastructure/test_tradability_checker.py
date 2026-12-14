"""Tests for CcxtTradabilityChecker and the null stand-in."""

from __future__ import annotations

from datetime import timedelta

import pytest

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.market_data.ccxt_tradability_checker import (
    CcxtTradabilityChecker,
    _to_ccxt_symbol,
)
from bot.infrastructure.market_data.null_tradability_checker import NullTradabilityChecker


# Symbol conversion


class TestToCcxtSymbol:
    def test_usdt_perp(self):
        result = _to_ccxt_symbol("BTCUSDT")
        assert "BTC/USDT:USDT" in result

    def test_usdc_perp(self):
        result = _to_ccxt_symbol("ETHUSDC")
        assert "ETH/USDC:USDC" in result

    def test_usdt_also_includes_spot_format(self):
        result = _to_ccxt_symbol("RLSUSDT")
        assert "RLS/USDT:USDT" in result
        assert "RLS/USDT" in result

    def test_unknown_suffix(self):
        result = _to_ccxt_symbol("BTCETH")
        assert result == ["BTCETH"]

    def test_usdt_bot_symbol_also_resolves_usdc_market(self):
        # Cross-stable: bot stores BTCUSDT (CEX convention) but the same base
        # exists on Lighter as BTC/USDC:USDC.
        result = _to_ccxt_symbol("BTCUSDT")
        assert "BTC/USDT:USDT" in result
        assert "BTC/USDC:USDC" in result
        assert "BTC/USDC" in result

    def test_usdc_bot_symbol_also_resolves_usdt_market(self):
        result = _to_ccxt_symbol("ETHUSDC")
        assert "ETH/USDC:USDC" in result
        assert "ETH/USDT:USDT" in result


# Fake CCXT client


class _FakeCcxtClient:
    """Minimal fake that mimics ccxt exchange with loaded markets."""

    def __init__(self, markets: dict) -> None:
        self._source_markets = markets
        self.markets = dict(markets)
        self.load_markets_call_count = 0

    async def load_markets(self) -> None:
        self.load_markets_call_count += 1
        self.markets = dict(self._source_markets)

    def update_markets(self, markets: dict) -> None:
        """Simulate market status change between refreshes."""
        self._source_markets = markets


def _market(active: bool, status: str = "TRADING") -> dict:
    return {"active": active, "info": {"status": status}}


# Core behavior


class TestCcxtTradabilityChecker:
    @pytest.mark.asyncio
    async def test_active_market_is_tradable(self):
        checker = CcxtTradabilityChecker()
        client = _FakeCcxtClient({"BTC/USDT:USDT": _market(True)})
        await checker.load(Exchange("binance"), client)

        assert checker.is_tradable(Symbol("BTCUSDT"), Exchange("binance")) is True

    @pytest.mark.asyncio
    async def test_inactive_market_is_not_tradable(self):
        checker = CcxtTradabilityChecker()
        client = _FakeCcxtClient({"RLS/USDT:USDT": _market(False, "SETTLING")})
        await checker.load(Exchange("binance"), client)

        assert checker.is_tradable(Symbol("RLSUSDT"), Exchange("binance")) is False

    @pytest.mark.asyncio
    async def test_delisted_market_is_not_tradable(self):
        checker = CcxtTradabilityChecker()
        client = _FakeCcxtClient({"PUP/USDT:USDT": _market(False, "DELISTED")})
        await checker.load(Exchange("aster"), client)

        assert checker.is_tradable(Symbol("PUPUSDT"), Exchange("aster")) is False

    @pytest.mark.asyncio
    async def test_symbol_not_in_markets_is_not_tradable(self):
        checker = CcxtTradabilityChecker()
        client = _FakeCcxtClient({"BTC/USDT:USDT": _market(True)})
        await checker.load(Exchange("binance"), client)

        assert checker.is_tradable(Symbol("XYZUSDT"), Exchange("binance")) is False

    # NOTE: The previous `test_exchange_not_loaded_fails_open` was deleted
    # because it pinned the old buggy fail-open default that this fix replaces.

    @pytest.mark.asyncio
    async def test_multiple_exchanges(self):
        checker = CcxtTradabilityChecker()

        binance = _FakeCcxtClient({"RLS/USDT:USDT": _market(False, "SETTLING")})
        okx = _FakeCcxtClient({"RLS/USDT:USDT": _market(True, "live")})

        await checker.load(Exchange("binance"), binance)
        await checker.load(Exchange("okx"), okx)

        assert checker.is_tradable(Symbol("RLSUSDT"), Exchange("binance")) is False
        assert checker.is_tradable(Symbol("RLSUSDT"), Exchange("okx")) is True

    @pytest.mark.asyncio
    async def test_spot_format_fallback(self):
        checker = CcxtTradabilityChecker()
        client = _FakeCcxtClient({"RLS/USDT": _market(False, "SETTLING")})
        await checker.load(Exchange("aster"), client)

        assert checker.is_tradable(Symbol("RLSUSDT"), Exchange("aster")) is False

    @pytest.mark.asyncio
    async def test_is_loaded(self):
        checker = CcxtTradabilityChecker()
        assert checker.is_loaded(Exchange("binance")) is False

        client = _FakeCcxtClient({"BTC/USDT:USDT": _market(True)})
        await checker.load(Exchange("binance"), client)

        assert checker.is_loaded(Exchange("binance")) is True
        assert checker.is_loaded(Exchange("okx")) is False

    @pytest.mark.asyncio
    async def test_lighter_usdc_format(self):
        checker = CcxtTradabilityChecker()
        client = _FakeCcxtClient(
            {
                "ETH/USDC:USDC": _market(True),
                "MKR/USDC:USDC": _market(False, "inactive"),
            }
        )
        await checker.load(Exchange("lighter"), client)

        assert checker.is_tradable(Symbol("ETHUSDC"), Exchange("lighter")) is True
        assert checker.is_tradable(Symbol("MKRUSDC"), Exchange("lighter")) is False


# Refresh behavior


class TestRefresh:
    @pytest.mark.asyncio
    async def test_maybe_refresh_skips_when_fresh(self):
        checker = CcxtTradabilityChecker(refresh_interval=timedelta(hours=1))
        client = _FakeCcxtClient({"BTC/USDT:USDT": _market(True)})
        await checker.load(Exchange("binance"), client)

        initial_count = client.load_markets_call_count

        # Immediate call should be a no-op (just loaded)
        await checker.maybe_refresh()

        assert client.load_markets_call_count == initial_count

    @pytest.mark.asyncio
    async def test_maybe_refresh_reloads_when_stale(self):
        # Use zero interval so refresh triggers immediately
        checker = CcxtTradabilityChecker(refresh_interval=timedelta(seconds=0))
        client = _FakeCcxtClient({"BTC/USDT:USDT": _market(True)})
        await checker.load(Exchange("binance"), client)

        initial_count = client.load_markets_call_count

        await checker.maybe_refresh()

        assert client.load_markets_call_count == initial_count + 1

    @pytest.mark.asyncio
    async def test_refresh_picks_up_status_change(self):
        """Symbol goes from inactive to active after refresh."""
        checker = CcxtTradabilityChecker(refresh_interval=timedelta(seconds=0))
        client = _FakeCcxtClient({"FOO/USDT:USDT": _market(False, "SETTLING")})
        await checker.load(Exchange("aster"), client)

        assert checker.is_tradable(Symbol("FOOUSDT"), Exchange("aster")) is False

        # Exchange re-enables the symbol
        client.update_markets({"FOO/USDT:USDT": _market(True, "TRADING")})
        await checker.maybe_refresh()

        assert checker.is_tradable(Symbol("FOOUSDT"), Exchange("aster")) is True

    @pytest.mark.asyncio
    async def test_refresh_picks_up_new_listing(self):
        """New symbol appears after refresh."""
        checker = CcxtTradabilityChecker(refresh_interval=timedelta(seconds=0))
        client = _FakeCcxtClient({"BTC/USDT:USDT": _market(True)})
        await checker.load(Exchange("binance"), client)

        assert checker.is_tradable(Symbol("NEWUSDT"), Exchange("binance")) is False

        client.update_markets(
            {
                "BTC/USDT:USDT": _market(True),
                "NEW/USDT:USDT": _market(True),
            }
        )
        await checker.maybe_refresh()

        assert checker.is_tradable(Symbol("NEWUSDT"), Exchange("binance")) is True

    @pytest.mark.asyncio
    async def test_refresh_picks_up_delisting(self):
        """Active symbol becomes inactive after refresh."""
        checker = CcxtTradabilityChecker(refresh_interval=timedelta(seconds=0))
        client = _FakeCcxtClient({"FOO/USDT:USDT": _market(True)})
        await checker.load(Exchange("aster"), client)

        assert checker.is_tradable(Symbol("FOOUSDT"), Exchange("aster")) is True

        client.update_markets({"FOO/USDT:USDT": _market(False, "DELISTED")})
        await checker.maybe_refresh()

        assert checker.is_tradable(Symbol("FOOUSDT"), Exchange("aster")) is False


# Integration scenarios


class TestScanTradabilityIntegration:
    @pytest.mark.asyncio
    async def test_rls_blocked_on_both_exchanges(self):
        checker = CcxtTradabilityChecker()

        binance = _FakeCcxtClient({"RLS/USDT:USDT": _market(False, "SETTLING")})
        aster = _FakeCcxtClient({"RLS/USDT:USDT": _market(False, "SETTLING")})

        await checker.load(Exchange("binance"), binance)
        await checker.load(Exchange("aster"), aster)

        assert checker.is_tradable(Symbol("RLSUSDT"), Exchange("binance")) is False
        assert checker.is_tradable(Symbol("RLSUSDT"), Exchange("aster")) is False

    @pytest.mark.asyncio
    async def test_rave_active_on_both(self):
        checker = CcxtTradabilityChecker()

        aster = _FakeCcxtClient({"RAVE/USDT:USDT": _market(True)})
        okx = _FakeCcxtClient({"RAVE/USDT:USDT": _market(True)})

        await checker.load(Exchange("aster"), aster)
        await checker.load(Exchange("okx"), okx)

        assert checker.is_tradable(Symbol("RAVEUSDT"), Exchange("aster")) is True
        assert checker.is_tradable(Symbol("RAVEUSDT"), Exchange("okx")) is True

    @pytest.mark.asyncio
    async def test_one_leg_inactive_blocks_pair(self):
        checker = CcxtTradabilityChecker()

        aster = _FakeCcxtClient({"FOO/USDT:USDT": _market(False, "DELISTED")})
        okx = _FakeCcxtClient({"FOO/USDT:USDT": _market(True)})

        await checker.load(Exchange("aster"), aster)
        await checker.load(Exchange("okx"), okx)

        long_ok = checker.is_tradable(Symbol("FOOUSDT"), Exchange("aster"))
        short_ok = checker.is_tradable(Symbol("FOOUSDT"), Exchange("okx"))

        assert long_ok is False
        assert short_ok is True
        assert not (long_ok and short_ok)


# Fail-closed semantics for unloaded exchanges
# Pre-fix: is_tradable returned True for any exchange whose markets had never
# been loaded - a fail-open default.


class TestFailClosedWhenUnloaded:
    def test_unloaded_exchange_returns_false(self):
        """An exchange we never called load() for must not be tradable."""
        checker = CcxtTradabilityChecker()
        # No load() calls at all - checker is empty.
        assert checker.is_tradable(Symbol("BTCUSDT"), Exchange("binance")) is False

    @pytest.mark.asyncio
    async def test_loading_one_exchange_does_not_open_others(self):
        """Loading binance must not fail-open OKX."""
        checker = CcxtTradabilityChecker()
        binance = _FakeCcxtClient({"BTC/USDT:USDT": _market(True)})
        await checker.load(Exchange("binance"), binance)

        assert checker.is_tradable(Symbol("BTCUSDT"), Exchange("binance")) is True
        assert checker.is_tradable(Symbol("BTCUSDT"), Exchange("okx")) is False

    @pytest.mark.asyncio
    async def test_after_load_known_symbol_is_tradable(self):
        """Sanity: fail-closed must not break the happy path post-load."""
        checker = CcxtTradabilityChecker()
        client = _FakeCcxtClient({"BTC/USDT:USDT": _market(True)})
        await checker.load(Exchange("binance"), client)

        assert checker.is_tradable(Symbol("BTCUSDT"), Exchange("binance")) is True

    @pytest.mark.asyncio
    async def test_after_load_unknown_symbol_is_not_tradable(self):
        """Symbol not in the loaded markets - same negative answer as before."""
        checker = CcxtTradabilityChecker()
        client = _FakeCcxtClient({"BTC/USDT:USDT": _market(True)})
        await checker.load(Exchange("binance"), client)

        # Reproduces the live H/EWY case shape: exchange is loaded but the
        # symbol simply isn't listed there.
        assert checker.is_tradable(Symbol("HUSDT"), Exchange("binance")) is False
        assert checker.is_tradable(Symbol("EWYUSDT"), Exchange("binance")) is False


# The two questions, undecorated


class TestListedVersusTradable:
    @pytest.mark.asyncio
    async def test_an_undecorated_checker_answers_both_the_same(self):
        """Only a decorator can make entry stricter than the market list."""
        checker = CcxtTradabilityChecker()
        client = _FakeCcxtClient({"BTC/USDT:USDT": _market(True), "OLD/USDT:USDT": _market(False)})
        await checker.load(Exchange("binance"), client)

        for sym in ("BTCUSDT", "OLDUSDT", "MISSINGUSDT"):
            assert checker.is_tradable(Symbol(sym), Exchange("binance")) is checker.is_listed(
                Symbol(sym), Exchange("binance")
            )

    def test_the_null_checker_says_yes_to_both(self):
        checker = NullTradabilityChecker()

        assert checker.is_tradable(Symbol("BTCUSDT"), Exchange("binance")) is True
        assert checker.is_listed(Symbol("BTCUSDT"), Exchange("binance")) is True


class TestUnloadedVenueIsReportedOnce:
    """The scanner asks about every pair on every tick."""

    def test_one_warning_however_many_symbols_are_asked(self):
        from structlog.testing import capture_logs

        checker = CcxtTradabilityChecker()
        with capture_logs() as logs:
            answers = [checker.is_listed(Symbol(f"COIN{i}USDT"), Exchange("edgex")) for i in range(50)]

        assert answers == [False] * 50, "still fail-closed for every symbol"
        reported = [entry for entry in logs if entry["event"] == "tradability_exchange_not_loaded"]
        assert len(reported) == 1
        assert reported[0]["exchange"] == "edgex"
        assert reported[0]["first_symbol"] == "COIN0USDT"

    def test_each_unloaded_venue_is_reported(self):
        from structlog.testing import capture_logs

        checker = CcxtTradabilityChecker()
        with capture_logs() as logs:
            for venue in ("edgex", "gate", "edgex", "gate"):
                checker.is_listed(Symbol("BTCUSDT"), Exchange(venue))

        reported = [entry["exchange"] for entry in logs if entry["event"] == "tradability_exchange_not_loaded"]
        assert reported == ["edgex", "gate"]
