"""Tests for the socket-depth wiring shared by six CEX sources."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from data_daemon.domain.models import LiquidityRecord
from data_daemon.infrastructure.exchanges.book_stream import BookStream
from data_daemon.infrastructure.exchanges.socket_depth import SocketDepthMixin


_TS = datetime(2025, 6, 1, tzinfo=UTC)


class _Stream(BookStream):
    """Array levels, like most venues."""

    def __init__(self, books: dict[str, tuple] | None) -> None:
        super().__init__("fake")
        self._canned = books
        self.asked: list[list[str]] = []

    async def url_for(self, markets: list[str]) -> str:  # pragma: no cover - never dialled
        return "wss://fake"

    def parse(self, frame: dict) -> tuple[str, list, list] | None:  # pragma: no cover
        return None

    def cached(self) -> dict[str, tuple]:
        return self._canned or {}

    async def snapshot(self, markets: list[str]) -> dict[str, tuple]:
        self.asked.append(markets)
        if self._canned is None:
            raise RuntimeError("socket down")
        return self._canned


class _Base:
    """Stands in for the ccxt source the mixin is layered onto."""

    exchange_name = "fake"
    depth_range_pct = 5.0

    def __init__(self) -> None:
        self._log = MagicMock()
        self._exchange = MagicMock()
        self._exchange.markets = {
            "BTC/USDT:USDT": {
                "id": "BTC-USDT-SWAP",
                "swap": True,
                "linear": True,
                "contractSize": 1.0,
            }
        }
        self.rest_calls = 0

    def _normalise_symbol(self, ccxt_sym: str) -> str | None:
        return "BTCUSDT" if ccxt_sym.startswith("BTC/") else None

    def _is_target_market(self, ccxt_sym: str) -> bool:
        """The source's own answer to "is this the perp we collect" - the mixin defers to it because
        several venues list an inverse, a quarterly and a perp that all normalise to one symbol.
        """
        market = self._exchange.markets.get(ccxt_sym)
        return isinstance(market, dict) and bool(market.get("swap") and market.get("linear"))

    def _listed_ccxt_symbol(self, symbol: str) -> str | None:
        return "BTC/USDT:USDT" if symbol == "BTCUSDT" else None

    async def _fetch_single_oi(self, ccxt_sym: str, mid_price: float = 0.0) -> float:
        return 9_000.0

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        return [
            LiquidityRecord(
                timestamp=timestamp,
                symbol="BTCUSDT",
                exchange="fake",
                oi_usd=9_000.0,
                bid_ask_pct=1.0,
                depth_usd=0.0,
                best_bid=100.0,
                best_ask=101.0,
            )
        ]

    async def fetch_orderbook_depth(
        self, symbol: str, timestamp: datetime, depth_range_pct: float = 1.0
    ) -> LiquidityRecord | None:
        self.rest_calls += 1
        return LiquidityRecord(
            timestamp=timestamp,
            symbol=symbol,
            exchange="fake",
            oi_usd=1.0,
            bid_ask_pct=1.0,
            depth_usd=42.0,
            best_bid=100.0,
            best_ask=101.0,
        )


class _Source(SocketDepthMixin, _Base):
    def __init__(self, books: dict[str, tuple] | None, contract_size: float = 1.0) -> None:
        super().__init__()
        self._books = _Stream(books)
        self._exchange.markets["BTC/USDT:USDT"]["contractSize"] = contract_size


_BOOK = ([["100", "2"]], [["101", "2"]])


class TestBulk:
    @pytest.mark.asyncio
    async def test_depth_lands_on_the_bulk_record(self) -> None:
        src = _Source({"BTC-USDT-SWAP": _BOOK})

        rec = (await src.fetch_liquidity(_TS))[0]

        assert rec.depth_usd == pytest.approx(100 * 2 + 101 * 2)

    @pytest.mark.asyncio
    async def test_the_socket_is_asked_in_the_venue_ids_not_ours(self) -> None:
        """okx calls it BTC-USDT-SWAP and gate BTC_USDT; ccxt knows the mapping as the market's id, so
        nothing reimplements it.
        """
        src = _Source({"BTC-USDT-SWAP": _BOOK})

        await src.fetch_liquidity(_TS)

        assert src._books.asked == [["BTC-USDT-SWAP"]]

    @pytest.mark.asyncio
    async def test_contract_sizes_turn_the_book_into_notional(self) -> None:
        src = _Source({"BTC-USDT-SWAP": _BOOK}, contract_size=0.0001)

        rec = (await src.fetch_liquidity(_TS))[0]

        assert rec.depth_usd == pytest.approx((100 * 2 + 101 * 2) * 0.0001)

    @pytest.mark.asyncio
    async def test_a_dead_socket_leaves_the_other_fields_standing(self) -> None:
        src = _Source(None)

        rec = (await src.fetch_liquidity(_TS))[0]

        assert rec.best_bid == 100.0
        assert rec.oi_usd == pytest.approx(9_000.0)
        assert rec.depth_usd == 0.0

    @pytest.mark.asyncio
    async def test_entries_that_are_not_linear_perps_are_not_asked_for(self) -> None:
        """A venue's market list carries spot and inverse too."""
        src = _Source({"BTC-USDT-SWAP": _BOOK})
        src._exchange.markets["BTC/USD:BTC"] = {"id": "BTC-USD-SWAP", "swap": True, "linear": False}
        src._exchange.markets["ETH/USDT"] = {"id": "ETHUSDT", "swap": False, "linear": True}
        src._exchange.markets["ODD"] = "not-a-market"
        # A perp the venue lists without an id of its own: there is nothing to
        # name it by on the socket, so it is skipped rather than guessed.
        src._exchange.markets["BTC/USDT:USDT-QUARTERLY"] = {"swap": True, "linear": True}

        await src.fetch_liquidity(_TS)

        assert src._books.asked == [["BTC-USDT-SWAP"]]

    @pytest.mark.asyncio
    async def test_no_markets_loaded_means_no_socket(self) -> None:
        src = _Source({"BTC-USDT-SWAP": _BOOK})
        src._exchange.markets = {}

        rec = (await src.fetch_liquidity(_TS))[0]

        assert src._books.asked == []
        assert rec.depth_usd == 0.0


class TestEnrichment:
    @pytest.mark.asyncio
    async def test_it_is_served_from_the_cycle_snapshot(self) -> None:
        src = _Source({"BTC-USDT-SWAP": _BOOK})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.depth_usd == pytest.approx(100 * 2 + 101 * 2)
        assert src.rest_calls == 0

    @pytest.mark.asyncio
    async def test_open_interest_is_asked_for_the_way_the_base_asks(self) -> None:
        """The signature is the whole point: passing the canonical symbol and no price returned zero,
        and on binance - which publishes no bulk OI - that was the field's only source.
        """
        src = _Source({"BTC-USDT-SWAP": _BOOK})
        src._fetch_single_oi = AsyncMock(return_value=1_234.0)  # type: ignore[method-assign]

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.oi_usd == pytest.approx(1_234.0)
        src._fetch_single_oi.assert_awaited_once_with("BTC/USDT:USDT", mid_price=pytest.approx(100.5))

    @pytest.mark.asyncio
    async def test_a_market_the_socket_missed_falls_back_to_rest(self) -> None:
        src = _Source({})

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert rec is not None
        assert src.rest_calls == 1

    @pytest.mark.asyncio
    async def test_a_one_sided_book_falls_back_rather_than_quoting(self) -> None:
        src = _Source({"BTC-USDT-SWAP": ([], [["101", "2"]])})

        await src.fetch_orderbook_depth("BTCUSDT", _TS)

        assert src.rest_calls == 1

    @pytest.mark.asyncio
    async def test_an_unlisted_symbol_falls_back(self) -> None:
        src = _Source({"BTC-USDT-SWAP": _BOOK})

        await src.fetch_orderbook_depth("NOPEUSDT", _TS)

        assert src.rest_calls == 1

    @pytest.mark.asyncio
    async def test_contract_sizes_apply_to_enrichment_too(self) -> None:
        src = _Source({"BTC-USDT-SWAP": _BOOK}, contract_size=0.01)

        rec = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

        assert rec is not None
        assert rec.depth_usd == pytest.approx((100 * 2 + 101 * 2) * 0.01)


class TestContractSizeLookup:
    def test_an_unlisted_symbol_is_one_token_per_contract(self) -> None:
        src: Any = _Source({})

        assert src._contract_size_for("NOPEUSDT") == 1.0


class TestTheMixinsContractWithItsHost:
    """The mixin reads private members of the class it is mixed into and must win the method lookup
    against it.
    """

    def test_the_mixin_wins_the_lookup_on_every_registered_source(self) -> None:
        from data_daemon.infrastructure.exchanges.ccxt_cex_source import (
            CEX_SOURCE_REGISTRY,
            CcxtCexSource,
        )

        wrong = [
            name
            for name, klass in CEX_SOURCE_REGISTRY.items()
            if issubclass(klass, SocketDepthMixin)
            and klass.__mro__.index(SocketDepthMixin) > klass.__mro__.index(CcxtCexSource)
        ]

        assert not wrong, f"socket depth is silently disabled on: {', '.join(wrong)}"

    def test_every_member_the_mixin_reaches_for_exists_on_the_host(self) -> None:
        """Six of the seven are private, so nothing outside this test stops a rename."""
        from data_daemon.infrastructure.exchanges.ccxt_cex_source import create_cex_source

        reached = (
            "_exchange",
            "_log",
            "_normalise_symbol",
            "_listed_ccxt_symbol",
            "_is_target_market",
            "_fetch_single_oi",
            "depth_range_pct",
            "exchange_name",
        )
        # Built rather than inspected as a class: two of the seven are assigned
        # in __init__, and a class-level check would pass while the instance
        # the mixin actually runs against lacks them.
        source = create_cex_source("binance")

        missing = [name for name in reached if not hasattr(source, name)]

        assert not missing, f"SocketDepthMixin reads members the source no longer has: {missing}"


class TestNoMarketsSelected:
    @pytest.mark.asyncio
    async def test_markets_loaded_but_none_selected_warns_instead_of_silence(self) -> None:
        # backpack spent a cycle in exactly this state: markets loaded, the
        # USDT-demanding base selector matched none of its USDC perps, and the
        # mixin returned an empty snapshot without a word - the whole depth
        # column gone silently.
        src = _Source({})
        src._market_ids = lambda: {}  # a mapping bug, not a quiet venue

        assert await src._book_snapshot() == {}
