"""Telling a market move from one venue's dislocation."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.services.price_consensus import (
    DEFAULT_MAX_DEVIATION,
    MIN_REFERENCES,
    ConsensusVerdict,
    judge_price,
    median_of,
)


_REFERENCES = [
    Decimal("0.2390"),  # binance
    Decimal("0.24121"),  # aster
    Decimal("0.2385"),
    Decimal("0.2402"),
    Decimal("0.2378"),
    Decimal("0.2411"),
    Decimal("0.2395"),
]


class TestTheVerdict:
    def test_the_dislocated_venue_is_an_outlier(self) -> None:
        verdict = judge_price(Decimal("0.4839"), _REFERENCES)

        assert verdict.is_outlier()
        assert verdict.deviation == pytest.approx(Decimal("1.0205"), abs=Decimal("0.001"))

    def test_the_other_leg_of_the_same_pair_is_not(self) -> None:
        assert not judge_price(Decimal("0.24121"), _REFERENCES).is_outlier()

    def test_ordinary_cross_venue_basis_passes(self) -> None:
        """Real basis between venues runs in tens of bps - the entry gate itself refuses pairs past
        0.5%.
        """
        assert not judge_price(Decimal("0.2402"), _REFERENCES).is_outlier()

    def test_deviation_is_measured_against_the_median_not_the_suspect(self) -> None:
        """Dividing by the dislocated price would shrink the very number meant to expose it: 0.4839 vs
        a 0.2395 median is 1.02 one way round and 0.51 the other.
        """
        verdict = judge_price(Decimal("0.4839"), _REFERENCES)

        assert verdict.deviation is not None
        assert verdict.deviation > Decimal("1")


class TestAbstention:
    """No verdict is not a pass - the caller must carry on as before."""

    def test_too_few_references_yields_no_verdict(self) -> None:
        verdict = judge_price(Decimal("0.4839"), [Decimal("0.239")])

        assert not verdict.judged
        assert not verdict.is_outlier()
        assert verdict.reference_count == 1

    def test_exactly_the_minimum_is_enough(self) -> None:
        verdict = judge_price(Decimal("0.4839"), [Decimal("0.239"), Decimal("0.240")])

        assert verdict.judged
        assert verdict.reference_count == MIN_REFERENCES

    def test_no_references_at_all_yields_no_verdict(self) -> None:
        assert not judge_price(Decimal("0.4839"), []).judged

    @pytest.mark.parametrize("bad", [Decimal(0), Decimal("-1")])
    def test_a_non_positive_price_cannot_be_judged(self, bad: Decimal) -> None:
        assert not judge_price(bad, _REFERENCES).judged

    def test_non_positive_references_do_not_vote(self) -> None:
        verdict = judge_price(Decimal("0.4839"), [Decimal("0.239"), Decimal(0), Decimal("-5")])

        assert verdict.reference_count == 1
        assert not verdict.judged


class TestMedian:
    def test_odd_count_takes_the_middle(self) -> None:
        assert median_of([Decimal(3), Decimal(1), Decimal(2)]) == Decimal(2)

    def test_even_count_averages_the_pair(self) -> None:
        assert median_of([Decimal(1), Decimal(2), Decimal(3), Decimal(4)]) == Decimal("2.5")

    def test_empty_has_none(self) -> None:
        assert median_of([]) is None

    def test_the_median_resists_a_second_liar(self) -> None:
        """Why a median and not a mean: one more broken venue drags an average toward the lie, and the
        whole point is to survive that.
        """
        refs = [Decimal("0.239"), Decimal("0.240"), Decimal("0.238"), Decimal("0.48"), Decimal("0.50")]

        assert median_of(refs) == Decimal("0.240")


class TestThreshold:
    def test_the_default_sits_between_the_two_populations(self) -> None:
        """Above any real basis, far below the 102% that was seen."""
        assert Decimal("0.01") < DEFAULT_MAX_DEVIATION < Decimal("1")

    def test_a_caller_may_tighten_it(self) -> None:
        verdict = ConsensusVerdict(reference_count=3, median=Decimal(1), deviation=Decimal("0.10"))

        assert not verdict.is_outlier()
        assert verdict.is_outlier(max_deviation=Decimal("0.05"))
