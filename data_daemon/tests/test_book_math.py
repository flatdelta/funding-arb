"""The one definition of the book measurement, pinned."""

from __future__ import annotations

import pytest

from data_daemon.infrastructure.exchanges.book_math import measure_book


class TestTwoSided:
    def test_touch_spread_and_banded_depth(self) -> None:
        m = measure_book(
            [(100.0, 5.0), (99.5, 10.0), (98.0, 20.0)],
            [(100.2, 4.0), (100.5, 8.0), (102.0, 15.0)],
            band_pct=1.0,
        )

        assert m.two_sided
        assert (m.best_bid, m.best_ask) == (100.0, 100.2)
        assert m.bid_ask_pct == pytest.approx(0.2 / 100.1 * 100)
        # mid 100.1, band 1.001: 98.0 and 102.0 sit outside.
        assert m.depth_usd == pytest.approx(100.0 * 5 + 99.5 * 10 + 100.2 * 4 + 100.5 * 8)

    def test_level_order_is_never_trusted(self) -> None:
        """apex ships bids ascending over its socket and descending over REST; the touch is max/min and
        the band is a filter, not a walk.
        """
        ordered = measure_book([(100.0, 1.0), (99.0, 1.0)], [(101.0, 1.0), (102.0, 1.0)], band_pct=5.0)
        shuffled = measure_book([(99.0, 1.0), (100.0, 1.0)], [(102.0, 1.0), (101.0, 1.0)], band_pct=5.0)

        assert ordered == shuffled

    def test_contract_size_scales_the_depth_and_only_the_depth(self) -> None:
        tokens = measure_book([(100.0, 5.0)], [(101.0, 5.0)], band_pct=5.0)
        contracts = measure_book([(100.0, 5.0)], [(101.0, 5.0)], band_pct=5.0, contract_size=0.01)

        assert contracts.depth_usd == pytest.approx(tokens.depth_usd * 0.01)
        assert (contracts.best_bid, contracts.best_ask) == (tokens.best_bid, tokens.best_ask)
        assert contracts.bid_ask_pct == tokens.bid_ask_pct

    def test_the_band_edge_is_inclusive(self) -> None:
        # mid 100, band 1.0: levels at 99.0 and 101.0 count.
        m = measure_book([(99.5, 1.0), (99.0, 1.0)], [(100.5, 1.0), (101.0, 1.0)], band_pct=1.0)

        assert m.depth_usd == pytest.approx(99.5 + 99.0 + 100.5 + 101.0)


class TestAnswersThatAreNotTwoSided:
    """A venue that answered was measured, whatever it answered with."""

    def test_an_empty_book_is_measured_at_zero(self) -> None:
        m = measure_book([], [], band_pct=1.0)

        assert not m.two_sided
        assert (m.depth_usd, m.bid_ask_pct) == (0.0, 0.0)
        assert (m.best_bid, m.best_ask) == (0.0, 0.0)

    def test_a_one_sided_book_keeps_the_touch_that_exists(self) -> None:
        m = measure_book([(0.05, 10.0)], [], band_pct=1.0)

        assert not m.two_sided
        assert (m.best_bid, m.best_ask) == (0.05, 0.0)
        assert m.depth_usd == 0.0

    def test_a_crossed_book_trusts_neither_touch(self) -> None:
        m = measure_book([(2.0, 1.0)], [(1.0, 1.0)], band_pct=1.0)

        assert not m.two_sided
        assert (m.best_bid, m.best_ask) == (0.0, 0.0)
        assert m.depth_usd == 0.0

    def test_a_locked_book_is_the_mark_echo_shape(self) -> None:
        """bid == ask is what a venue echoing its mark into both sides looks like; its zero spread
        would read as flawless liquidity.
        """
        m = measure_book([(100.0, 5.0)], [(100.0, 4.0)], band_pct=1.0)

        assert not m.two_sided
        assert m.depth_usd == 0.0


class TestLevelHygiene:
    def test_non_positive_prices_and_sizes_do_not_vote(self) -> None:
        m = measure_book(
            [(100.0, 1.0), (0.0, 5.0), (-1.0, 5.0), (99.0, 0.0)],
            [(101.0, 1.0), (0.0, 5.0)],
            band_pct=5.0,
        )

        assert (m.best_bid, m.best_ask) == (100.0, 101.0)
        assert m.depth_usd == pytest.approx(100.0 + 101.0)
