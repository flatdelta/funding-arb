"""The two floors a candidate has to clear before it can open."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

from bot.application.services.tick_orchestrator import TickOrchestrator
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.percentages import Ratio
from bot.tests.unit.domain.entities._builders import make_pair_stats


def _opp(score: str = "0.61", net: str = "2.00") -> ScoredOpportunity:
    return ScoredOpportunity(
        stats=make_pair_stats(),
        score=Ratio.from_fraction(score),
        persistence_score=Ratio.zero(),
        breakeven_score=Ratio.zero(),
        magnitude_score=Ratio.zero(),
        streak_score=Ratio.zero(),
        entry_penalty=Ratio.zero(),
        breakeven_hours=Decimal(9),
        expected_daily_funding=Money(Decimal(1)),
        ev_funding_usd=Decimal(net) + Decimal("1.00"),
        ev_fees_usd=Decimal("1.00"),
    )


def _orchestrator(*, min_score: str = "0.55", min_net: str = "0") -> TickOrchestrator:
    orch = object.__new__(TickOrchestrator)
    orch._settings = SimpleNamespace(min_entry_score=Decimal(min_score), min_expected_net_usd=Decimal(min_net))
    return orch


class TestEntryFloors:
    def test_a_candidate_clearing_both_floors_opens(self) -> None:
        assert _orchestrator(min_net="1.00")._below_entry_floor(_opp()) is None

    def test_the_score_floor_is_checked_first(self) -> None:
        """A candidate under the entry score cannot open whatever its EV says - EntryValidator compares
        that very number.
        """
        assert _orchestrator(min_net="1.00")._below_entry_floor(_opp(score="0.10")) == "score"

    def test_a_trade_that_cannot_clear_its_own_cost_is_refused(self) -> None:
        assert _orchestrator(min_net="3.00")._below_entry_floor(_opp(net="2.00")) == "expected_net"

    def test_the_floor_is_off_at_zero(self) -> None:
        """Default behaviour: EV is printed, not enforced."""
        negative = replace(_opp(), ev_fees_usd=Decimal(99))
        assert _orchestrator()._below_entry_floor(negative) is None
