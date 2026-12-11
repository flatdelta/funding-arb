"""Parquet-backed FundingRateReader."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import polars as pl
import structlog

from data_daemon.domain.models import FundingRateSample
from data_daemon.domain.ports import FundingRateReader
from shared.market_data_schema import FUNDING_RATES_PYARROW_SCHEMA, partition_files_since, scan_dataset


log = structlog.get_logger()


class ParquetFundingRateReader(FundingRateReader):
    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)

    def read_recent_samples(self, symbols: set[str] | None, since: datetime) -> list[FundingRateSample]:
        if not self._root.exists() or (symbols is not None and not symbols):
            return []

        relevant_files = partition_files_since(self._root, since)
        if not relevant_files:  # pragma: no cover - empty dataset window
            return []

        try:
            scanned = (
                scan_dataset(relevant_files, FUNDING_RATES_PYARROW_SCHEMA)
                .collect()
                .filter(pl.col("timestamp") >= since)
            )
            if symbols is not None:
                scanned = scanned.filter(pl.col("symbol").is_in(list(symbols)))
            df = scanned.sort("timestamp")
        except OSError as exc:  # pragma: no cover - parquet IO failure
            log.warning("funding_parquet_read_failed", error=str(exc))
            return []

        samples: list[FundingRateSample] = []
        for row in df.iter_rows(named=True):
            try:
                rate_8h = float(row["rate_8h"] or 0)
            except ValueError, TypeError:  # pragma: no cover - guard against malformed parquet rows
                continue
            samples.append(FundingRateSample(symbol=row["symbol"], exchange=row["exchange"], rate_8h=rate_8h))
        return samples
