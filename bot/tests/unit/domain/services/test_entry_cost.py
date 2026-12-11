"""The book estimate the scorer prices a leg's crossing with."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.domain.services.entry_cost import BOOK_IMPACT_FACTOR, book_impact_bps


def test_half_spread_plus_size_times_calibration() -> None:
    # 0.10% spread -> 5 bps half; 100 * 300 / 28 000 = 1.07 bps; x1.17
    bps = book_impact_bps(bid_ask_pct=Decimal("0.10"), depth_usd=Decimal(28_000), notional_usd=Decimal(300))
    assert bps == pytest.approx(Decimal("7.10"), abs=Decimal("0.01"))


def test_size_walks_the_book() -> None:
    small = book_impact_bps(bid_ask_pct=Decimal("0.10"), depth_usd=Decimal(28_000), notional_usd=Decimal(300))
    large = book_impact_bps(bid_ask_pct=Decimal("0.10"), depth_usd=Decimal(28_000), notional_usd=Decimal(1_800))
    assert small is not None
    assert large is not None
    assert large > small


@pytest.mark.parametrize(("spread", "depth"), [("0", "28000"), ("0.10", "0"), ("-0.1", "28000")])
def test_unmeasured_book_is_none_not_free(spread: str, depth: str) -> None:
    assert book_impact_bps(bid_ask_pct=Decimal(spread), depth_usd=Decimal(depth), notional_usd=Decimal(300)) is None


def test_factor_is_the_live_fill_calibration() -> None:
    assert Decimal("1.17") == BOOK_IMPACT_FACTOR
    raw = book_impact_bps(
        bid_ask_pct=Decimal("0.10"), depth_usd=Decimal(30_000), notional_usd=Decimal(300), factor=Decimal(1)
    )
    assert raw == Decimal(6)
