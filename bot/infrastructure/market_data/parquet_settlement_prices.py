"""ParquetSettlementPrices - hourly marks for pricing funding settlements."""

from __future__ import annotations

import time
from bisect import bisect_right
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl
import structlog

from bot.domain.value_objects.symbol import Exchange, Symbol


logger = structlog.get_logger()

_LOOKBACK_DAYS = 20  # > max_hold (14d) with margin
_TOLERANCE = timedelta(hours=2)  # same staleness bound the backtester uses


class ParquetSettlementPrices:
    def __init__(self, prices_path: str | Path, *, reload_sec: float = 3600.0) -> None:
        self._root = Path(prices_path)
        self._reload_sec = reload_sec
        # (symbol, exchange) -> (loaded_monotonic, [ts...], [price...])
        self._cache: dict[tuple[str, str], tuple[float, list[datetime], list[Decimal]]] = {}

    def price_at(self, symbol: Symbol, exchange: Exchange, at: datetime) -> Decimal | None:
        key = (str(symbol), str(exchange))
        cached = self._cache.get(key)
        if cached is None or time.monotonic() - cached[0] > self._reload_sec:
            cached = self._load(key)
            self._cache[key] = cached
        _, stamps, prices = cached
        i = bisect_right(stamps, at)
        if i == 0:
            return None
        if at - stamps[i - 1] > _TOLERANCE:
            return None
        return prices[i - 1]

    def _load(self, key: tuple[str, str]) -> tuple[float, list[datetime], list[Decimal]]:
        symbol, exchange = key
        files = sorted(self._root.glob("dt=*/*.parquet"))[-_LOOKBACK_DAYS * 24 :]
        # Partitions are daily; the slice above over-selects harmlessly when
        # there are fewer files than 20 days x 24 (one file per day).
        try:
            frames = [
                pl.read_parquet(f, columns=["timestamp", "symbol", "exchange", "price"])
                .filter((pl.col("symbol") == symbol) & (pl.col("exchange") == exchange))
                .select(["timestamp", "price"])
                for f in files
            ]
            df = pl.concat(frames).sort("timestamp") if frames else None
        except Exception as exc:
            logger.warning(
                "settlement_prices_load_failed",
                symbol=symbol,
                exchange=exchange,
                error=str(exc)[:200],
            )
            return (time.monotonic(), [], [])
        if df is None or df.height == 0:
            return (time.monotonic(), [], [])
        return (
            time.monotonic(),
            list(df["timestamp"]),
            [Decimal(str(v)) for v in df["price"]],
        )
