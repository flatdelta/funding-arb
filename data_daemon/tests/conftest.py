from __future__ import annotations

import pytest

from data_daemon.tests import (
    FakeHeartbeatWriter,
    FakeMarketDataWriter,
    FakeWatchlistStore,
)


@pytest.fixture
def writer() -> FakeMarketDataWriter:
    return FakeMarketDataWriter()


@pytest.fixture
def watchlist_store() -> FakeWatchlistStore:
    return FakeWatchlistStore()


@pytest.fixture
def heartbeat_writer() -> FakeHeartbeatWriter:
    return FakeHeartbeatWriter()


def stub_lighter_stats(src: object, rows: dict[str, dict] | None = None) -> None:
    """Point a LighterDexSource at a fixed ``market_stats:all`` snapshot."""

    class _Stats:
        @staticmethod
        async def snapshot() -> dict[str, dict]:
            if rows is None:
                raise RuntimeError("socket down")
            return rows

    src._stats = _Stats()  # type: ignore[attr-defined]


def lighter_row(symbol: str, *, bid: str = "0", ask: str = "0", oi: str = "0") -> dict:
    """One market's entry in the ``market_stats:all`` frame."""
    return {
        "symbol": symbol,
        "best_bid_price": bid,
        "best_ask_price": ask,
        "open_interest": oi,
    }


def stub_pacifica_books(src: object, books: dict[str, tuple] | None = None) -> None:
    """Point a PacificaDexSource at a fixed ``book`` snapshot."""

    class _Books:
        @staticmethod
        async def snapshot() -> dict[str, tuple]:
            if books is None:
                raise RuntimeError("socket down")
            return books

    src._books = _Books()  # type: ignore[attr-defined]


def pacifica_book(bid: str = "100.0", ask: str = "100.5", size: str = "2") -> tuple:
    """One market's two sides, in the venue's own level shape."""
    return (
        [{"p": bid, "a": size, "n": 1}],
        [{"p": ask, "a": size, "n": 1}],
    )


def stub_dydx_books(src: object, books: dict[str, tuple] | None = None) -> None:
    """Point a DydxSource at a fixed ``v4_orderbook`` snapshot."""

    class _Books:
        @staticmethod
        def cached() -> dict[str, tuple]:
            return books or {}

        @staticmethod
        async def snapshot(tickers: list[str]) -> dict[str, tuple]:
            if books is None:
                raise RuntimeError("socket down")
            return books

    src._books = _Books()  # type: ignore[attr-defined]


def dydx_book(bid: str = "100", ask: str = "101", size: str = "2") -> tuple:
    """One market's two sides, in the venue's own level shape."""
    return ([{"price": bid, "size": size}], [{"price": ask, "size": size}])


def stub_aster_books(src: object, books: dict[str, tuple] | None = None) -> None:
    """Point a Binance-style source at a fixed ``@depth20`` snapshot."""

    from data_daemon.infrastructure.exchanges.binance_style_books import BinanceStyleBookStream

    real = BinanceStyleBookStream("aster", "wss://fake/")

    class _Books:
        bid_ask = real.bid_ask
        depth_usd = real.depth_usd

        @staticmethod
        def cached() -> dict[str, tuple]:
            return books or {}

        @staticmethod
        async def snapshot(symbols: list[str]) -> dict[str, tuple]:
            if books is None:
                raise RuntimeError("socket down")
            return books

    src._books = _Books()  # type: ignore[attr-defined]


def aster_book(bid: str = "100", ask: str = "101", size: str = "2") -> tuple:
    """One market's two sides, in the venue's array level shape."""
    return ([[bid, size]], [[ask, size]])


def stub_hl_books(src: object, books: dict[str, tuple] | None = None) -> None:
    """Point a HyperliquidSource at a fixed ``l2Book`` snapshot."""

    class _Books:
        @staticmethod
        def cached() -> dict[str, tuple]:
            return books or {}

        @staticmethod
        async def snapshot(coins: list[str]) -> dict[str, tuple]:
            if books is None:
                raise RuntimeError("socket down")
            return books

    src._books = _Books()  # type: ignore[attr-defined]


def hl_book(bid: str = "100", ask: str = "101", size: str = "2") -> tuple:
    """One coin's two sides, in the venue's level shape."""
    return ([{"px": bid, "sz": size, "n": 1}], [{"px": ask, "sz": size, "n": 1}])
