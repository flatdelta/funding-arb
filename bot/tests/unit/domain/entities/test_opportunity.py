"""Tests for ScoredOpportunity value object."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.errors import InvalidQuantityError
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.percentages import Ratio
from bot.domain.value_objects.symbol import Symbol
from bot.tests.unit.domain.entities._builders import make_pair_stats


def _make_opp(score: str = "0.7", breakeven_h: str = "24") -> ScoredOpportunity:
    return ScoredOpportunity(
        stats=make_pair_stats(),
        score=Ratio.from_fraction(score),
        persistence_score=Ratio.from_fraction("0.8"),
        breakeven_score=Ratio.from_fraction("0.6"),
        magnitude_score=Ratio.from_fraction("0.5"),
        streak_score=Ratio.from_fraction("0.7"),
        entry_penalty=Ratio.from_fraction("0.1"),
        breakeven_hours=Decimal(breakeven_h),
        expected_daily_funding=Money.usd("0.25"),
    )


class TestScoredOpportunity:
    def test_valid_construction(self):
        opp = _make_opp()
        assert opp.score.fraction == Decimal("0.7")
        assert opp.breakeven_hours == Decimal(24)

    def test_symbol_passthrough(self):
        opp = _make_opp()
        assert opp.symbol == Symbol("BTCUSDT")

    def test_pair_passthrough(self):
        opp = _make_opp()
        assert opp.pair.long_exchange.name == "aster"
        assert opp.pair.short_exchange.name == "binance"

    def test_rejects_negative_breakeven_hours(self):
        with pytest.raises(InvalidQuantityError):
            _make_opp(breakeven_h="-1")

    def test_frozen(self):
        opp = _make_opp()
        with pytest.raises(AttributeError):
            opp.score = Ratio.one()  # type: ignore[misc]

    def test_hashable(self):
        a = _make_opp()
        b = _make_opp()
        assert a == b
        assert hash(a) == hash(b)
