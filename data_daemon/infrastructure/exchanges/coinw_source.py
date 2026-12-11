"""CoinW perp adapter - REST for everything except the number that matters."""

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


log = structlog.get_logger()

_REST_BASE = "https://api.coinw.com"
_WS_URL = "wss://ws.futurescw.com/perpum"

# Without an Origin the socket handshake is refused with 403.
_WS_HEADERS = {
    "Origin": "https://www.coinw.com",
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
}

# Every contract is a separate subscribe, so the socket is quiet only once the
# venue has worked through them all. Long enough to let it, short enough that a
# stalled feed does not hold the collection cycle.
_WS_IDLE_TIMEOUT_SEC = 20.0
_WS_TOTAL_BUDGET_SEC = 90.0

# Published limit is 5 req/s; stay under it on the per-symbol depth calls.
_REST_MIN_INTERVAL_SEC = 0.25

_DEFAULT_INTERVAL_HOURS = 8


def _norm_symbol(name: str, quote: str = "usdt") -> str:
    """``BTC`` + ``usdt`` -> ``BTCUSDT``, the canonical dataset form."""
    base = (name or "").upper()
    tail = (quote or "usdt").upper()
    return base if base.endswith(tail) else f"{base}{tail}"


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None


def _parse_levels(levels: list | None) -> list[tuple[float, float]]:
    """This venue's level dialect - ``{"p": price, "m": size}`` - parsed for ``measure_book``, which
    owns the arithmetic.
    """
    out: list[tuple[float, float]] = []
    for level in levels or []:
        if not isinstance(level, dict):
            continue
        price = _to_float(level.get("p"))
        size = _to_float(level.get("m"))
        if price and size is not None:
            out.append((price, size))
    return out


class CoinwSource(
    FundingSource,
    PriceSource,
    LiquiditySource,
    ExchangeConnection,
):
    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._log = log.bind(exchange="coinw")
        # canonical symbol -> (pairCode as the venue spells it, base for REST)
        self._contracts: dict[str, tuple[str, str]] = {}
        self._intervals: dict[str, int] = {}
        self._last_call: float = 0.0

    @property
    def exchange_name(self) -> str:
        return "coinw"

    # lifecycle

    async def connect(self) -> None:
        self._session = aiohttp.ClientSession(headers=_WS_HEADERS)
        self._log.info("coinw_connected")

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._log.info("coinw_disconnected")

    # transport

    async def _get(self, path: str) -> Any:
        assert self._session is not None, "call connect() first"
        loop = asyncio.get_running_loop()
        wait = _REST_MIN_INTERVAL_SEC - (loop.time() - self._last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_call = loop.time()
        async with self._session.get(f"{_REST_BASE}{path}") as resp:
            return await resp.json(content_type=None)

    async def _ensure_contracts(self) -> dict[str, tuple[str, str]]:
        if self._contracts:
            return self._contracts
        payload = await self._get("/v1/perpum/instruments")
        rows = payload.get("data") if isinstance(payload, dict) else None
        contracts: dict[str, tuple[str, str]] = {}
        intervals: dict[str, int] = {}
        for row in rows or []:
            if not isinstance(row, dict) or row.get("status") != "online":
                continue
            name = row.get("name")
            base = row.get("base")
            if not name or not base:
                continue
            symbol = _norm_symbol(str(name), str(row.get("quote") or "usdt"))
            contracts[symbol] = (str(name), str(base))
            period = int(_to_float(row.get("settledPeriod")) or _DEFAULT_INTERVAL_HOURS)
            intervals[symbol] = period if period > 0 else _DEFAULT_INTERVAL_HOURS
        self._contracts = contracts
        self._intervals = intervals
        return contracts

    # funding

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        """Live rates from the socket - see the module docstring on why the REST endpoint of the same
        name must not be used.
        """
        contracts = await self._ensure_contracts()
        if not contracts:
            return []
        rates = await self._stream_funding(contracts)
        records: list[FundingRateRecord] = []
        for symbol, (rate, hours) in rates.items():
            interval = hours or self._intervals.get(symbol, _DEFAULT_INTERVAL_HOURS)
            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=symbol,
                    exchange="coinw",
                    rate=rate,
                    rate_8h=rate * 8 / interval,
                    interval_hours=interval,
                    predicted_rate=None,
                )
            )
        self._log.info("coinw_funding_collected", contracts=len(contracts), rates=len(records))
        return records

    async def _stream_funding(self, contracts: dict[str, tuple[str, str]]) -> dict[str, tuple[float, int]]:
        """One socket, one subscribe per contract, first push from each."""
        assert self._session is not None, "call connect() first"
        by_pair = {pair.lower(): symbol for symbol, (pair, _base) in contracts.items()}
        out: dict[str, tuple[float, int]] = {}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _WS_TOTAL_BUDGET_SEC
        async with self._session.ws_connect(_WS_URL, heartbeat=None) as ws:
            for pair, _base in contracts.values():
                await ws.send_json(
                    {"event": "sub", "params": {"biz": "futures", "pairCode": pair, "type": "funding_rate"}}
                )
            while len(out) < len(by_pair) and loop.time() < deadline:
                try:
                    msg = await asyncio.wait_for(ws.receive(), timeout=_WS_IDLE_TIMEOUT_SEC)
                except TimeoutError:
                    break
                if msg.type is not aiohttp.WSMsgType.TEXT:
                    break
                payload = json.loads(msg.data)
                if payload.get("channel") == "subscribe":
                    continue
                data = payload.get("data")
                if not isinstance(data, dict) or "r" not in data:
                    continue
                pair = str(payload.get("pairCode") or data.get("n") or "").lower()
                symbol = by_pair.get(pair)
                rate = _to_float(data.get("r"))
                if symbol is None or rate is None or symbol in out:
                    continue
                hours = int(_to_float(data.get("h")) or 0)
                out[symbol] = (rate, hours if hours > 0 else 0)
        return out

    # prices

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        contracts = await self._ensure_contracts()
        payload = await self._get("/v1/perpumPublic/tickers")
        rows = payload.get("data") if isinstance(payload, dict) else None
        records: list[PriceRecord] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            symbol = _norm_symbol(str(row.get("name") or ""), str(row.get("quote_coin") or "usdt"))
            if symbol not in contracts:
                continue
            price = _to_float(row.get("fair_price")) or _to_float(row.get("last_price"))
            if price and price > 0:
                records.append(PriceRecord(timestamp=timestamp, symbol=symbol, exchange="coinw", price=price))
        return records

    # liquidity

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        """No bulk book and no bulk open interest on this venue."""
        await self._ensure_contracts()
        return []

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        contracts = await self._ensure_contracts()
        entry = contracts.get(symbol)
        if entry is None:
            return None
        _pair, base = entry
        try:
            payload = await self._get(f"/v1/perpumPublic/depth?base={base}")
        except Exception as exc:  # pragma: no cover - per-call transient guard
            # Raise so the collector's ErrorCounters sees it; an absent book
            # returns None below instead.
            self._log.warning("coinw_orderbook_failed", symbol=symbol, error=str(exc)[:200])
            raise
        book = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(book, dict) or ("bids" not in book and "asks" not in book):
            # not an empty book - the reply has no book shape at all.
            return None
        m = measure_book(
            _parse_levels(book.get("bids")),
            _parse_levels(book.get("asks")),
            band_pct=depth_range_pct,
        )
        # An empty or one-sided book - the keys present, the arrays bare - is
        # an ANSWER: depth 0, measured.
        return LiquidityRecord(
            timestamp=timestamp,
            symbol=symbol,
            exchange="coinw",
            oi_usd=0.0,
            bid_ask_pct=m.bid_ask_pct,
            depth_usd=m.depth_usd,
            best_bid=m.best_bid,
            best_ask=m.best_ask,
            depth_basis="book",
        )
