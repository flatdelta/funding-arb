"""Read funding-rate parquet dataset produced by data_daemon's ``ParquetMarketDataWriter``."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import polars as pl

from api.api_platform.application.errors import DataUnavailableError
from api.funding_view.domain.views import FundingAggregate
from shared.market_data_schema import FUNDING_RATES_PYARROW_SCHEMA, partition_files_since, scan_dataset


# Re-exported for callers that import the aggregate alongside the reader; the
# canonical definition now lives in the domain layer (#9).
__all__ = ["FundingAggregate", "ParquetFundingReader"]


class ParquetFundingReader:
    def __init__(self, path: Path) -> None:
        # `path` is the dataset root directory containing `dt=YYYY-MM-DD`
        # subdirs (the path is the parquet *table*, not a single file).
        self._root = path

    def read_aggregates_since(self, since: datetime) -> list[FundingAggregate]:
        """Return one ``FundingAggregate`` per (symbol, exchange) seen in ``[since, inf)``, ordered
        ascending by ``(symbol, exchange)``.
        """
        if not self._root.exists():
            raise DataUnavailableError(f"funding parquet dataset not found: {self._root}")

        files = partition_files_since(self._root, since)
        if not files:
            return []

        agg = (
            scan_dataset(files, FUNDING_RATES_PYARROW_SCHEMA)
            .filter(pl.col("timestamp") >= since)
            .sort("timestamp")
            .group_by(["symbol", "exchange"])
            .agg(
                pl.col("timestamp").last().alias("ts_last"),
                pl.col("timestamp").first().alias("ts_first"),
                pl.col("rate").last().alias("rate_last"),
                pl.col("rate_8h").last().alias("rate_8h_last"),
                pl.col("interval_hours").last().alias("iv_last"),
                pl.col("predicted_rate").last().alias("pred_last"),
                pl.col("rate_8h").mean().alias("rate_8h_avg"),
                pl.len().alias("samples"),
            )
            .sort(["symbol", "exchange"])
            .collect()
        )
        if agg.is_empty():  # pragma: no cover - guard for files-found-but-all-out-of-window
            return []

        return [
            FundingAggregate(
                timestamp=row["ts_last"],
                symbol=row["symbol"],
                exchange=row["exchange"],
                rate_latest=float(row["rate_last"]),
                rate_8h_latest=float(row["rate_8h_last"]),
                interval_hours_latest=int(row["iv_last"]),
                predicted_rate_latest=(float(row["pred_last"]) if row["pred_last"] is not None else None),
                avg_rate_8h=float(row["rate_8h_avg"]),
                samples=int(row["samples"]),
                first_timestamp=row["ts_first"],
            )
            for row in agg.iter_rows(named=True)
        ]
