"""Hyperliquid native API adapter."""

from __future__ import annotations

import contextlib
from datetime import datetime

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
from data_daemon.infrastructure.exchanges.hyperliquid_books import HyperliquidBookStream


log = structlog.get_logger()

_BASE_URL = "https://api.hyperliquid.xyz/info"


# HL uses ``k`` to denote a 1000x contract multiplier on memecoin perps; the
# corresponding Binance/Aster/Bybit listings use ``1000`` as prefix. Both carry
# the same x1000 contract size - the only difference is the prefix letter.
_HL_K_TO_CEX_1000_PREFIX: dict[str, str] = {
    "kPEPE": "1000PEPE",
    "kBONK": "1000BONK",
    "kFLOKI": "1000FLOKI",
    "kSHIB": "1000SHIB",
    "kLUNC": "1000LUNC",
    "kDOGS": "1000DOGS",
    "kNEIRO": "1000NEIRO",
}
_CEX_1000_TO_HL_K_PREFIX: dict[str, str] = {v: k for k, v in _HL_K_TO_CEX_1000_PREFIX.items()}


def _normalize_perp_symbol(name: str) -> str:
    """HL universe name -> normalised CSV symbol with USDT quote suffix."""
    name = _HL_K_TO_CEX_1000_PREFIX.get(name, name)
    return name if name.endswith("USDT") else f"{name}USDT"


def denormalize_to_hl_coin(symbol: str) -> str:
    """CSV symbol -> HL ``coin`` field expected by the l2Book payload."""
    coin = symbol.replace("USDT", "")
    return _CEX_1000_TO_HL_K_PREFIX.get(coin, coin)


def _is_collectible_perp_name(name: str) -> bool:
    """Filter out non-mainstream-perp universe entries."""
    if not name:
        return False
    if name.startswith(("#", "@")):
        return False
    return ":" not in name and "/" not in name


def _impact_quote(ctx: dict) -> tuple[float, float]:
    """``impactPxs`` as a last-resort quote."""
    try:
        impact = ctx.get("impactPxs") or []
        bid = float(impact[0]) if len(impact) > 0 and impact[0] else 0.0
        ask = float(impact[1]) if len(impact) > 1 and impact[1] else 0.0
    except TypeError, ValueError, IndexError:
        return 0.0, 0.0
    return (bid, ask) if ask > bid > 0 else (0.0, 0.0)


class HyperliquidSource(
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
        self._books = HyperliquidBookStream()
        self._session: aiohttp.ClientSession | None = None
        self._log = log.bind(exchange="hyperliquid")

    @property
    def exchange_name(self) -> str:
        return "hyperliquid"

    # lifecycle

    async def connect(self) -> None:
        self._session = aiohttp.ClientSession()
        self._log.info("hl_connected")

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._log.info("hl_disconnected")

    # funding

    async def fetch_funding_rates(self, timestamp: datetime) -> list[FundingRateRecord]:
        data = await self._post({"type": "metaAndAssetCtxs"})
        if not data or len(data) < 2:
            return []

        meta, contexts = data[0], data[1]
        universe = meta.get("universe", [])
        records: list[FundingRateRecord] = []

        for i, asset in enumerate(universe):
            name = asset.get("name", "")
            if not _is_collectible_perp_name(name) or asset.get("isDelisted"):
                continue
            symbol = _normalize_perp_symbol(name)
            if i >= len(contexts):
                break
            ctx = contexts[i]

            funding = ctx.get("funding", 0)
            if isinstance(funding, str):
                funding = float(funding)

            records.append(
                FundingRateRecord(
                    timestamp=timestamp,
                    symbol=symbol,
                    exchange="hyperliquid",
                    rate=funding,
                    rate_8h=funding * 8,  # HL field is hourly (UI ground-truth)
                    interval_hours=1,
                    predicted_rate=None,
                )
            )
        return records

    # prices

    async def fetch_prices(self, timestamp: datetime) -> list[PriceRecord]:
        data = await self._post({"type": "allMids"})
        if not data or not isinstance(data, dict):
            return []
        records: list[PriceRecord] = []
        for symbol, price_str in data.items():
            if not _is_collectible_perp_name(symbol):
                continue
            with contextlib.suppress(ValueError, TypeError):
                records.append(
                    PriceRecord(
                        timestamp=timestamp,
                        symbol=_normalize_perp_symbol(symbol),
                        exchange="hyperliquid",
                        price=float(price_str),
                    )
                )
        return records

    # liquidity

    async def fetch_liquidity(self, timestamp: datetime) -> list[LiquidityRecord]:
        data = await self._post({"type": "metaAndAssetCtxs"})
        if not data or len(data) < 2:
            return []

        meta, contexts = data[0], data[1]
        records: list[LiquidityRecord] = []
        names: list[tuple[str, str, float, dict]] = []

        for i, asset in enumerate(meta.get("universe", [])):
            name = asset.get("name", "")
            if not _is_collectible_perp_name(name) or asset.get("isDelisted"):
                continue
            symbol = _normalize_perp_symbol(name)
            if i >= len(contexts):
                break
            ctx = contexts[i]

            mid_px = 0.0  # second try-block reads mid_px even if first one raises
            try:
                oi_coins = float(ctx.get("openInterest", 0))
                mid_px = float(ctx.get("midPx", 0) or 0)
                oi_usd = oi_coins * mid_px
            except TypeError, ValueError:
                oi_usd = 0.0

            names.append((name, symbol, oi_usd, ctx))

        books = await self._book_snapshot([n for n, _s, _o, _c in names])
        for name, symbol, oi_usd, ctx in names:
            book = books.get(name)
            bid_px, ask_px = HyperliquidBookStream.bid_ask(book) if book else (0.0, 0.0)
            depth_usd = HyperliquidBookStream.depth_usd(book, self.depth_range_pct) if book else 0.0
            if not (bid_px and ask_px):
                bid_px, ask_px = _impact_quote(ctx)
            mid = (bid_px + ask_px) / 2 if bid_px and ask_px else 0.0
            records.append(
                LiquidityRecord(
                    timestamp=timestamp,
                    symbol=symbol,
                    exchange="hyperliquid",
                    oi_usd=oi_usd,
                    bid_ask_pct=((ask_px - bid_px) / mid * 100) if mid > 0 else 0.0,
                    depth_usd=depth_usd,
                    best_bid=bid_px,
                    best_ask=ask_px,
                    depth_basis="book" if book else "",
                )
            )
        return records

    async def _book_snapshot(self, coins: list[str]) -> dict[str, tuple[list, list]]:
        try:
            return await self._books.snapshot(coins)
        except Exception as exc:
            # Degrade to the impactPxs picture rather than report a venue whose
            # coins have no books.
            self._log.warning("hl_books_failed", error=str(exc)[:200])
            return {}

    async def fetch_orderbook_depth(
        self,
        symbol: str,
        timestamp: datetime,
        depth_range_pct: float = 1.0,
    ) -> LiquidityRecord | None:
        coin = denormalize_to_hl_coin(symbol)
        try:
            book = await self._post({"type": "l2Book", "coin": coin})
            if not book or not isinstance(book, dict):
                return None

            if "levels" not in book:
                # An error reply is a dict without the book key; only a
                # book-shaped reply counts as a measurement.
                return None
            levels = book.get("levels") or [[], []]
            bids = levels[0] if len(levels) > 0 else []
            asks = levels[1] if len(levels) > 1 else []
            m = measure_book(
                [(float(lvl["px"]), float(lvl["sz"])) for lvl in bids if isinstance(lvl, dict)],
                [(float(lvl["px"]), float(lvl["sz"])) for lvl in asks if isinstance(lvl, dict)],
                band_pct=depth_range_pct,
            )

            # An empty or one-sided book is an ANSWER - depth 0, measured.
            return LiquidityRecord(
                timestamp=timestamp,
                symbol=symbol,
                exchange="hyperliquid",
                oi_usd=0.0,
                bid_ask_pct=m.bid_ask_pct,
                depth_usd=m.depth_usd,
                best_bid=m.best_bid,
                best_ask=m.best_ask,
                depth_basis="book",
            )
        except Exception as exc:
            # Raise so the collector's ErrorCounters counts it (see
            # ccxt_cex_source for rationale); "no data" paths return None above.
            self._log.warning("hl_orderbook_failed", symbol=symbol, error=str(exc))
            raise

    # transport

    async def _post(self, payload: dict) -> dict | list | None:
        assert self._session is not None, "call connect() first"
        async with self._session.post(
            _BASE_URL,
            json=payload,
            headers={"Content-Type": "application/json"},
        ) as resp:
            data: dict | list | None = await resp.json()
            return data
