"""Wiring a venue's book socket into its liquidity pass."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from data_daemon.domain.models import LiquidityRecord
from data_daemon.infrastructure.exchanges.book_stream import Book, BookSource
from data_daemon.infrastructure.exchanges.contract_units import contract_size


class SocketDepthMixin:
    """Adds socket-measured depth to a ccxt-backed source."""

    # Set by the concrete source. A websocket reader on six venues, a paced
    # REST sweep on backpack - the mixin only ever needed the four calls in
    # :class:`BookSource`, never the transport.
    _books: BookSource

    def _market_ids(self) -> dict[str, str]:
        """``{venue id: canonical symbol}`` for this venue's perps."""
        out: dict[str, str] = {}
        for ccxt_sym, market in (getattr(self._exchange, "markets", None) or {}).items():
            if not isinstance(market, dict) or not self._is_target_market(ccxt_sym):
                continue
            norm = self._normalise_symbol(ccxt_sym)
            native = market.get("id")
            if norm and native:
                out.setdefault(str(native), norm)
        return out

    def _contract_size_for(self, canonical: str) -> float:
        """Base tokens per contract, for turning a book into notional."""
        ccxt_sym = self._listed_ccxt_symbol(canonical)
        return contract_size(self._exchange, ccxt_sym) if ccxt_sym else 1.0

    async def _book_snapshot(self) -> dict[str, Book]:
        """This cycle's books, keyed by canonical symbol."""
        ids = self._market_ids()
        if not ids:
            # A venue with markets loaded but none selected is a MAPPING bug
            # wearing the costume of a quiet venue, and it costs the whole
            # depth column without a word. backpack spent one cycle like this:
            # the base `_is_target_market` demands a USDT settle and backpack
            # is USDC-only, so every market was filtered out and the mixin
            # returned an empty snapshot in silence.
            if getattr(self._exchange, "markets", None):
                self._log.warning("socket_books_no_markets_selected", venue=self.exchange_name)
            return {}
        try:
            books = await self._books.snapshot(sorted(ids))
        except Exception as exc:
            # Degrade to quotes-only rather than report a venue whose markets
            # have no books.
            self._log.warning("socket_books_failed", error=str(exc)[:200])
            return {}
        return {norm: books[native] for native, norm in ids.items() if native in books}

    def _depth_of(self, canonical: str, book: Book, depth_range_pct: float) -> float:
        return self._books.depth_usd(book, depth_range_pct) * self._contract_size_for(canonical)

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """Bulk records carry depth, measured over the venue's socket."""
        records = await super().fetch_liquidity(timestamp)  # type: ignore[misc]
        books = await self._book_snapshot()
        return [
            replace(
                record,
                depth_usd=self._depth_of(record.symbol, book, self.depth_range_pct),
                depth_basis="book",
            )
            if (book := books.get(record.symbol))
            else record
            for record in records
        ]

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        """Served from the cycle's snapshot; REST only for what it missed."""
        native = {v: k for k, v in self._market_ids().items()}.get(symbol)
        book = self._books.cached().get(native) if native else None
        ccxt_sym = self._listed_ccxt_symbol(symbol)
        if book and ccxt_sym:
            bid, ask = self._books.bid_ask(book)
            if bid and ask:
                mid = (bid + ask) / 2
                return LiquidityRecord(
                    timestamp=timestamp,
                    symbol=symbol,
                    exchange=self.exchange_name,
                    oi_usd=await self._fetch_single_oi(ccxt_sym, mid_price=mid),
                    bid_ask_pct=(ask - bid) / mid * 100,
                    depth_usd=self._depth_of(symbol, book, depth_range_pct),
                    best_bid=bid,
                    best_ask=ask,
                    depth_basis="book",
                )
        record: LiquidityRecord | None = await super().fetch_orderbook_depth(  # type: ignore[misc]
            symbol, timestamp, depth_range_pct
        )
        return record

    # Declared, not defined: these live on the source this is mixed into, and a
    # body here would override it - the mixin comes first in the MRO.
    if TYPE_CHECKING:
        _exchange: Any
        _log: Any
        depth_range_pct: float

        @property
        def exchange_name(self) -> str: ...

        def _normalise_symbol(self, ccxt_sym: str) -> str | None: ...

        def _listed_ccxt_symbol(self, symbol: str) -> str | None: ...

        def _is_target_market(self, ccxt_symbol: str) -> bool: ...

        async def _fetch_single_oi(self, ccxt_sym: str, mid_price: float = 0.0) -> float: ...
