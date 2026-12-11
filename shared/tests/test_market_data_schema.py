from __future__ import annotations

import polars as pl
import pytest

from shared.market_data_schema import (
    FUNDING_RATES_COLUMNS,
    FUNDING_RATES_PYARROW_SCHEMA,
    LIQUIDITY_PYARROW_SCHEMA,
    PRICES_HOURLY_PYARROW_SCHEMA,
    SchemaMismatchError,
    polars_schema_from,
    verify_headers,
)


class TestVerifyHeaders:
    def test_passes_on_match(self) -> None:
        verify_headers(FUNDING_RATES_COLUMNS, FUNDING_RATES_COLUMNS)

    def test_raises_on_none(self) -> None:
        with pytest.raises(SchemaMismatchError, match="no header row"):
            verify_headers(None, FUNDING_RATES_COLUMNS)

    def test_raises_on_mismatch(self) -> None:
        with pytest.raises(SchemaMismatchError, match="header mismatch"):
            verify_headers(("symbol", "timestamp"), FUNDING_RATES_COLUMNS)


class TestPolarsSchemaFrom:
    """`polars_schema_from` is the single derivation readers pin their scan schema from - assert it
    reproduces the pyarrow contract exactly (the `us`-tz-aware timestamp especially).
    """

    def test_prices_schema_derivation_is_exact(self) -> None:
        assert polars_schema_from(PRICES_HOURLY_PYARROW_SCHEMA) == {
            "timestamp": pl.Datetime("us", "UTC"),
            "symbol": pl.String(),
            "exchange": pl.String(),
            "price": pl.Float64(),
            "price_time": pl.Datetime("us", "UTC"),
        }

    def test_funding_schema_covers_all_column_types(self) -> None:
        derived = polars_schema_from(FUNDING_RATES_PYARROW_SCHEMA)
        assert derived["timestamp"] == pl.Datetime("us", "UTC")
        assert derived["symbol"] == pl.String()
        assert derived["rate_8h"] == pl.Float64()
        assert derived["interval_hours"] == pl.Float64()

    def test_liquidity_schema_keys_match_pyarrow(self) -> None:
        derived = polars_schema_from(LIQUIDITY_PYARROW_SCHEMA)
        assert list(derived) == LIQUIDITY_PYARROW_SCHEMA.names
