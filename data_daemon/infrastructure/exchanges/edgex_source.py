"""edgeX perp DEX adapter - public quote WebSocket, v2 universe."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

import aiohttp
import structlog

from data_daemon.domain.models import FundingRateRecord, LiquidityRecord, PriceRecord
from data_daemon.domain.ports import (
    ExchangeConnection,
    FundingSource,
    LiquiditySource,
    PriceSource,
)
from data_daemon.infrastructure.exchanges.book_math import measure_book
from data_daemon.infrastructure.exchanges.book_stream import SNAPSHOT_TTL_SEC as _SNAPSHOT_TTL_SEC
from data_daemon.infrastructure.exchanges.edgex_books import EdgexBookStream


log = structlog.get_logger()

_WS_URL = "wss://edgex-quote-prod-v2.edgex.exchange/api/v1/public/ws"


_WS_TIMEOUT_SEC = 25.0


def _norm_symbol(contract_name: str) -> str:
    """``BTCUSDC`` -> ``BTCUSDT``, the canonical suffix in this dataset."""
    for quote in ("USDC", "USDT", "USD"):
        if contract_name.endswith(quote):
            return f"{contract_name[: -len(quote)]}USDT"
    return f"{contract_name}USDT"


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


def _level_price(level: Any) -> object:
    """A depth level is ``[price, size]`` on v2, ``{price, size}`` on v1."""
    if isinstance(level, dict):
        return level.get("price")
    return level[0] if isinstance(level, list | tuple) and level else None


def _level_size(level: Any) -> object:
    if isinstance(level, dict):
        return level.get("size")
    return level[1] if isinstance(level, list | tuple) and len(level) > 1 else None


def _parse_levels(levels: list | None) -> list[tuple[float, float]]:
    """This venue's level dialects - dicts or arrays - parsed for ``measure_book``, which owns the
    arithmetic.
    """
    out: list[tuple[float, float]] = []
    for level in levels or []:
        price = _to_float(_level_price(level))
        size = _to_float(_level_size(level))
        if price and size is not None:
            out.append((price, size))
    return out


def _interval_hours(row: dict) -> int:
    """Settlement cadence implied by the contract's own schedule."""
    current = _to_float(row.get("fundingTime"))
    following = _to_float(row.get("nextFundingTime"))
    # `is not None`, not truthiness: a timestamp of 0 is a value, not an
    # absence, and reading it as missing would silently pin the cadence to the
    # fallback.
    if current is not None and following is not None and following > current:
        hours = round((following - current) / 3_600_000)
        if hours > 0:
            return hours
    return 4


class EdgexSource(
    FundingSource,
    PriceSource,
    LiquiditySource,
    ExchangeConnection,
):
    # Window for depth measured during the BULK pass. Only sources that measure
    # it there use this (dydx, pacifica); the enrichment pass gets it as an
    # argument.
    depth_range_pct: float = 1.0

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._log = log.bind(exchange="edgex")
        self._snapshot: list[dict] = []
        self._snapshot_at: float = 0.0
        self._symbol_to_id: dict[str, str] = {}
        self._books = EdgexBookStream()

    @property
    def exchange_name(self) -> str:
        return "edgex"

    # lifecycle

    async def connect(self) -> None:
        self._session = aiohttp.ClientSession()
        self._log.info("edgex_connected")

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._log.info("edgex_disconnected")

    # transport

    async def _subscribe_once(self, channels: tuple[str, ...]) -> dict[str, list[dict]]:
        """Open a socket, take the first snapshot of each channel, close."""
        assert self._session is not None, "call connect() first"
        pending = set(channels)
        out: dict[str, list[dict]] = {}
        async with self._session.ws_connect(_WS_URL, heartbeat=None) as ws:
            for channel in channels:
                await ws.send_json({"type": "subscribe", "channel": channel})
            while pending:
                msg = await asyncio.wait_for(ws.receive(), timeout=_WS_TIMEOUT_SEC)
                if msg.type is not aiohttp.WSMsgType.TEXT:
                    break
                payload = json.loads(msg.data)
                kind = payload.get("type")
                if kind == "ping":
                    await ws.send_json({"type": "pong", "time": payload.get("time")})
                    continue
                if kind == "error":
                    raise RuntimeError(f"edgex ws error: {str(payload)[:200]}")
                if kind != "quote-event":
                    continue
                channel = str(payload.get("channel") or "")
                data = (payload.get("content") or {}).get("data") or []
                if channel in pending and data:
                    out[channel] = [row for row in data if isinstance(row, dict)]
                    pending.discard(channel)
        return out

    async def _tickers(self) -> list[dict]:
        """Every contract's ticker, held for one collection cycle."""
        now = asyncio.get_running_loop().time()
        if self._snapshot and (now - self._snapshot_at) < _SNAPSHOT_TTL_SEC:
            return self._snapshot
        frames = await self._subscribe_once(("ticker.all.1s",))
        rows = [
            row
            for row in frames.get("ticker.all.1s", [])
            # A closed market quotes a stale book, so skip it whatever it is.
            # That happens to hide edgeX's 62 stock and ETF perps at weekends,
            # but it is not a tradfi filter: v2 dropped v1's `isStock` flag, so
            # those listings are caught downstream by the shared tradfi
            # blacklist, same as on every other venue.
            if row.get("contractName") and row.get("marketOpen", True)
        ]
        self._snapshot = rows
        self._snapshot_at = now
        self._symbol_to_id = {_norm_symbol(str(r["contractName"])): str(r["contractId"]) for r in rows}
        return rows

    # funding

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        records: list[FundingRateRecord] = []
        for row in await self._tickers():
            rate = _to_float(row.get("fundingRate"))
            if rate is None:
                continue
            interval = _interval_hours(row)
            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=_norm_symbol(str(row["contractName"])),
                    exchange="edgex",
                    rate=rate,
                    rate_8h=rate * 8 / interval,
                    interval_hours=interval,
                    predicted_rate=None,
                )
            )
        return records

    # prices

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        records: list[PriceRecord] = []
        for row in await self._tickers():
            price = _to_float(row.get("markPrice")) or _to_float(row.get("indexPrice"))
            if price and price > 0:
                records.append(
                    PriceRecord(
                        timestamp=timestamp,
                        symbol=_norm_symbol(str(row["contractName"])),
                        exchange="edgex",
                        price=price,
                    )
                )
        return records

    # liquidity

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """Open interest and top-of-book for every contract."""
        rows = await self._tickers()
        books = await self._book_snapshot([str(r["contractId"]) for r in rows])
        records: list[LiquidityRecord] = []
        for row in rows:
            bid = _to_float(row.get("bestBidPrice")) or 0.0
            ask = _to_float(row.get("bestAskPrice")) or 0.0
            if not (ask > bid > 0):
                continue
            mid = (bid + ask) / 2
            mark = _to_float(row.get("markPrice")) or mid
            oi_base = _to_float(row.get("openInterest")) or 0.0
            book = books.get(str(row["contractId"]))
            records.append(
                LiquidityRecord(
                    timestamp=timestamp,
                    symbol=_norm_symbol(str(row["contractName"])),
                    exchange="edgex",
                    oi_usd=oi_base * mark,
                    bid_ask_pct=(ask - bid) / mid * 100,
                    depth_usd=self._books.depth_usd(book, self.depth_range_pct) if book else 0.0,
                    best_bid=bid,
                    best_ask=ask,
                    depth_basis="book" if book else "",
                )
            )
        return records

    async def _book_snapshot(self, contract_ids: list[str]) -> dict[str, tuple[list, list]]:
        """Every contract's book on one connection, once per cycle."""
        try:
            return await self._books.snapshot(contract_ids)
        except Exception as exc:
            self._log.warning("edgex_books_failed", error=str(exc)[:200])
            return {}

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        """Resting notional within ``depth_range_pct`` of mid."""
        if not self._symbol_to_id:
            await self._tickers()
        cid = self._symbol_to_id.get(symbol)
        if cid is None:
            return None
        try:
            frames = await self._subscribe_once((f"depth.{cid}.15",))
        except Exception as exc:  # pragma: no cover - per-call transient guard
            # Raise so the collector's ErrorCounters records it; a book that is
            # genuinely absent returns None below instead.
            self._log.warning("edgex_orderbook_failed", symbol=symbol, error=str(exc)[:200])
            raise
        rows = next(iter(frames.values()), [])
        if not rows:
            # No frame arrived for this contract - a silent socket is a failed
            # read, not an empty book.
            return None
        book = rows[0]
        m = measure_book(
            _parse_levels(book.get("bids")),
            _parse_levels(book.get("asks")),
            band_pct=depth_range_pct,
        )
        return LiquidityRecord(
            timestamp=timestamp,
            symbol=symbol,
            exchange="edgex",
            oi_usd=0.0,
            bid_ask_pct=m.bid_ask_pct,
            depth_usd=m.depth_usd,
            best_bid=m.best_bid,
            best_ask=m.best_ask,
            depth_basis="book",
        )
