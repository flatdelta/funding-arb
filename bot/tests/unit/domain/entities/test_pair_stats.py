"""Tests for PairStats value object."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.errors import InvalidQuantityError
from bot.tests.unit.domain.entities._builders import make_pair_stats


class TestPairStats:
    def test_valid_construction(self):
        stats = make_pair_stats()
        assert stats.total_samples == 280
        assert stats.stability_3d.fraction == Decimal("0.8")

    def test_frozen(self):
        stats = make_pair_stats()
        with pytest.raises(AttributeError):
            stats.total_samples = 999  # type: ignore[misc]

    def test_rejects_negative_samples(self):
        from bot.domain.entities.pair_stats import PairStats
        from bot.domain.value_objects.funding_rate import FundingRate
        from bot.domain.value_objects.money import Price
        from bot.domain.value_objects.percentages import (
            AnnualRate,
            Ratio,
            SlippagePct,
        )
        from bot.domain.value_objects.spread import Spread
        from bot.domain.value_objects.symbol import (
            Exchange,
            ExchangeKind,
            ExchangePair,
            Symbol,
        )

        with pytest.raises(InvalidQuantityError):
            PairStats(
                symbol=Symbol("X"),
                pair=ExchangePair(
                    long_exchange=Exchange("aster"),
                    short_exchange=Exchange("binance"),
                    dex_side=ExchangeKind.DEX,
                ),
                current_spread=Spread(
                    long_rate=FundingRate.zero(8),
                    short_rate=FundingRate.zero(8),
                ),
                long_price=Price.of("1"),
                short_price=Price.of("1"),
                avg_spread_apr_3d=AnnualRate.zero(),
                avg_spread_apr_7d=AnnualRate.zero(),
                stability_3d=Ratio.zero(),
                stability_7d=Ratio.zero(),
                streak_hours=Decimal(0),
                max_negative_streak_h=Decimal(0),
                spread_decay_4h=Ratio.zero(),
                total_samples=-1,  # invalid!
                data_hours=Decimal(0),
                entry_basis=SlippagePct.zero(),
                liquidity_score=Ratio.one(),
            )

    def test_hashable(self):
        a = make_pair_stats()
        b = make_pair_stats()
        assert a == b
        assert hash(a) == hash(b)
