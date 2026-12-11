"""Tests for domain model invariants."""

from datetime import UTC, datetime

import pytest

from data_daemon.domain.models import (
    FundingRateRecord,
    Heartbeat,
    LiquidityRecord,
    PriceRecord,
    ms_to_datetime,
)


_TS = datetime(2025, 1, 1, tzinfo=UTC)


class TestFundingRateRecord:
    def test_frozen(self) -> None:
        r = FundingRateRecord(_TS, "BTC", "binance", 0.001, 0.001, 8)
        with pytest.raises(AttributeError):
            r.rate = 0.002  # type: ignore[misc]

    def test_predicted_rate_optional(self) -> None:
        r = FundingRateRecord(_TS, "BTC", "binance", 0.001, 0.001, 8)
        assert r.predicted_rate is None
        r2 = FundingRateRecord(_TS, "BTC", "binance", 0.001, 0.001, 8, predicted_rate=0.0005)
        assert r2.predicted_rate == 0.0005


class TestPriceRecord:
    def test_slots(self) -> None:
        r = PriceRecord(_TS, "ETHUSDT", "okx", 3000.0)
        assert r.price == 3000.0
        assert not hasattr(r, "__dict__")

    def test_price_time_optional(self) -> None:
        r = PriceRecord(_TS, "ETHUSDT", "okx", 3000.0)
        assert r.price_time is None
        r2 = PriceRecord(_TS, "ETHUSDT", "okx", 3000.0, price_time=_TS)
        assert r2.price_time == _TS


class TestMsToDatetime:
    def test_converts_epoch_ms(self) -> None:
        assert ms_to_datetime(1_735_689_600_000) == datetime(2025, 1, 1, tzinfo=UTC)

    def test_none_and_nonpositive_return_none(self) -> None:
        assert ms_to_datetime(None) is None
        assert ms_to_datetime(0) is None
        assert ms_to_datetime(-5) is None


class TestLiquidityRecord:
    def test_defaults(self) -> None:
        r = LiquidityRecord(_TS, "BTC", "aster", 100_000, 0.05)
        assert r.depth_usd == 0.0
        assert r.best_bid == 0.0


class TestHeartbeat:
    def test_default_lists(self) -> None:
        hb = Heartbeat(ts="2025-01-01T00:00:00", tick=0)
        assert hb.cex == []
        assert hb.dex == []
