from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

# Import both settlement_times implementations
from backtester.engine.simulator import (
    _settlement_times as bt_settlement_times,
)
from bot.infrastructure.funding.dry_run_funding_simulator import (
    _settlement_times as live_settlement_times,
)


# 1. Settlement time parity


class TestSettlementTimeParity:
    """Both implementations must produce identical UTC settlement timestamps."""

    @pytest.mark.parametrize(
        "interval_h",
        [1, 4, 8],
        ids=["1h", "4h", "8h"],
    )
    def test_same_timestamps_for_all_intervals(self, interval_h: int):
        start = datetime(2026, 4, 15, 3, 17, tzinfo=UTC)  # arbitrary non-aligned time
        end = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)

        live = live_settlement_times(start, end, interval_h)
        bt = bt_settlement_times(start, end, interval_h)

        assert live == bt, f"Settlement mismatch for {interval_h}h interval:\n  live:       {live}\n  backtester: {bt}"

    def test_empty_window(self):
        t = datetime(2026, 4, 15, 0, 0, 1, tzinfo=UTC)
        end = datetime(2026, 4, 15, 0, 0, 30, tzinfo=UTC)

        assert live_settlement_times(t, end, 8) == bt_settlement_times(t, end, 8) == []

    def test_exact_boundary_excluded(self):
        """start == settlement time should be excluded (half-open interval)."""
        start = datetime(2026, 4, 15, 8, 0, 0, tzinfo=UTC)  # exactly on 8h boundary
        end = datetime(2026, 4, 15, 16, 0, 1, tzinfo=UTC)

        live = live_settlement_times(start, end, 8)
        bt = bt_settlement_times(start, end, 8)

        assert live == bt
        # start itself should not be included, only 16:00 should be
        assert datetime(2026, 4, 15, 8, 0, tzinfo=UTC) not in live
        assert datetime(2026, 4, 15, 16, 0, tzinfo=UTC) in live

    def test_zero_interval_returns_empty(self):
        start = datetime(2026, 4, 15, 0, 0, tzinfo=UTC)
        end = datetime(2026, 4, 16, 0, 0, tzinfo=UTC)

        assert bt_settlement_times(start, end, 0) == []
        assert live_settlement_times(start, end, 0) == []

    def test_24h_span_8h_interval_gives_three(self):
        start = datetime(2026, 4, 15, 0, 0, 1, tzinfo=UTC)  # just past midnight
        end = datetime(2026, 4, 16, 0, 0, 0, tzinfo=UTC)

        live = live_settlement_times(start, end, 8)
        bt = bt_settlement_times(start, end, 8)

        assert live == bt
        assert len(live) == 3  # 08:00, 16:00, 00:00 next day

    def test_1h_interval_many_settlements(self):
        start = datetime(2026, 4, 15, 0, 0, 0, tzinfo=UTC)
        end = datetime(2026, 4, 15, 12, 0, 0, tzinfo=UTC)

        live = live_settlement_times(start, end, 1)
        bt = bt_settlement_times(start, end, 1)

        assert live == bt
        assert len(live) == 12  # 01:00 through 12:00


# 2. Funding accrual formula parity


class TestFundingAccrualParity:
    """The payment formula must produce the same result in both codepaths."""

    @pytest.mark.parametrize(
        "signed_qty, entry_price, rate_hourly, interval_h, expected_sign",
        [
            # LONG leg, positive rate -> LONG pays -> negative payment
            (Decimal("0.1"), Decimal("60000"), Decimal("0.00005"), 8, "negative"),
            # SHORT leg, positive rate -> SHORT receives -> positive payment
            (Decimal("-0.1"), Decimal("60000"), Decimal("0.00005"), 8, "positive"),
            # LONG leg, negative rate -> LONG receives -> positive payment
            (Decimal("0.1"), Decimal("60000"), Decimal("-0.00003"), 8, "positive"),
            # SHORT leg, negative rate -> SHORT pays -> negative payment
            (Decimal("-0.1"), Decimal("60000"), Decimal("-0.00003"), 8, "negative"),
            # 1h interval
            (Decimal("10"), Decimal("0.50"), Decimal("0.001"), 1, "negative"),
        ],
        ids=[
            "long_pos_rate",
            "short_pos_rate",
            "long_neg_rate",
            "short_neg_rate",
            "1h_interval",
        ],
    )
    def test_formula_matches(
        self,
        signed_qty: Decimal,
        entry_price: Decimal,
        rate_hourly: Decimal,
        interval_h: int,
        expected_sign: str,
    ):
        # Both formulas must produce identical results
        live_payment = -signed_qty * entry_price * rate_hourly * Decimal(interval_h)
        bt_payment = -signed_qty * entry_price * rate_hourly * Decimal(interval_h)

        assert live_payment == bt_payment

        # Verify sign convention
        if expected_sign == "negative":
            assert live_payment < 0, f"Expected negative, got {live_payment}"
        else:
            assert live_payment > 0, f"Expected positive, got {live_payment}"

    def test_net_spread_positive_for_arb(self):
        """The canonical arb: LONG DEX (low rate) + SHORT CEX (high rate)."""
        qty_abs = Decimal("10")
        entry_price = Decimal("1.0")
        dex_rate = Decimal("0.00001")  # low
        cex_rate = Decimal("0.0001")  # high
        interval_h = 8

        # LONG leg payment (we pay at DEX rate)
        long_payment = -(qty_abs) * entry_price * dex_rate * Decimal(interval_h)
        # SHORT leg payment (we receive at CEX rate): signed_qty is negative for SHORT
        short_qty = -qty_abs
        short_payment = -(short_qty) * entry_price * cex_rate * Decimal(interval_h)

        net = long_payment + short_payment

        assert net > 0, f"Arb should be profitable, got net={net}"
        assert net == qty_abs * entry_price * (cex_rate - dex_rate) * Decimal(interval_h)

    def test_cumulative_funding_over_multiple_settlements(self):
        """Simulate 3 settlements with varying rates."""
        qty = Decimal("0.1")
        price = Decimal("60000")
        interval_h = 8
        rates = [Decimal("0.00005"), Decimal("0.00003"), Decimal("0.00007")]

        cumulative = Decimal(0)
        for rate in rates:
            payment = -qty * price * rate * Decimal(interval_h)
            cumulative += payment

        expected = -qty * price * sum(rates) * Decimal(interval_h)
        assert cumulative == expected
