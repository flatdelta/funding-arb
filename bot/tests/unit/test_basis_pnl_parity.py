"""Cross-boundary parity: api basis PnL == bot domain basis PnL (#mod-4)."""

from __future__ import annotations

import pytest

from api.trading_view.infrastructure.latest_prices_reader import compute_unrealized_basis
from bot.domain.value_objects.money import Price
from bot.tests.unit.domain.entities._builders import (
    FROZEN_TIME,
    make_entry_slippage,
    make_long_fill,
    make_position,
    make_short_fill,
)


# Each row: long entry, short entry, long qty, short qty, long current, short current.
_GRID = [
    ("100", "100", "1", "1", "110", "110"),  # symmetric move -> 0 (delta-neutral)
    ("100", "100", "2", "2", "105", "100"),  # long leg wins
    ("100", "100", "1.5", "1.5", "100", "95"),  # short leg wins
    ("250.5", "248.0", "3", "3", "260", "240"),  # asymmetric entry/current prices
    ("0.0001", "0.00011", "10000", "10000", "0.00012", "0.0001"),  # tiny-price exotic
    ("100", "100", "1", "1", "90", "115"),  # both legs lose
]


@pytest.mark.parametrize(("le", "se", "lq", "sq", "lc", "sc"), _GRID)
def test_basis_pnl_parity(le: str, se: str, lq: str, sq: str, lc: str, sc: str) -> None:
    pos = make_position()
    pos.open(
        long_fill=make_long_fill(qty=lq, price=le),
        short_fill=make_short_fill(qty=f"-{sq}", price=se),
        entry_slippage=make_entry_slippage(),
        occurred_at=FROZEN_TIME,
    )
    bot_val = pos.unrealized_basis_pnl(
        long_current_price=Price.of(lc),
        short_current_price=Price.of(sc),
    )
    api_val = compute_unrealized_basis(
        long_leg_price=float(le),
        short_leg_price=float(se),
        long_quantity=float(lq),
        short_quantity=-float(sq),  # short leg quantity is stored negative
        long_current=float(lc),
        short_current=float(sc),
    )
    assert api_val is not None
    assert float(bot_val.amount) == pytest.approx(api_val, rel=1e-9, abs=1e-9)


@pytest.mark.parametrize(("le", "se", "lq", "sq", "lc", "sc"), _GRID)
def test_leg_pnls_sum_to_unrealized_basis(le: str, se: str, lq: str, sq: str, lc: str, sc: str) -> None:
    # The per-leg decomposition (_leg_pnls) and the summed total
    # (compute_unrealized_basis) share one source (shared.position_pnl), so the
    # legs must always sum to the total.
    from api.trading_view.infrastructure.positions_reader import _leg_pnls

    kwargs = {
        "long_leg_price": float(le),
        "short_leg_price": float(se),
        "long_quantity": float(lq),
        "short_quantity": -float(sq),
        "long_current": float(lc),
        "short_current": float(sc),
    }
    long_pnl, short_pnl = _leg_pnls(**kwargs)
    assert long_pnl is not None and short_pnl is not None
    assert long_pnl + short_pnl == pytest.approx(compute_unrealized_basis(**kwargs), rel=1e-9, abs=1e-9)
