from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.ports.executor import ExecutorPort, LegExecutionResult
from bot.application.services.maker_execution_policy import FillEvent, LegSpec
from bot.domain.value_objects.money import Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


T0 = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)


def _leg() -> LegSpec:
    return LegSpec(
        side=Side.LONG,
        symbol=Symbol("BTCUSDT"),
        exchange=Exchange("binance"),
        quantity=Quantity(Decimal(10)),
    )


def _fill(qty: str = "5") -> FillEvent:
    return FillEvent(
        price=Decimal(100),
        qty=Decimal(qty),
        fee_usd=Decimal("0.01"),
        fee_currency="USDT",
        is_maker=True,
        exchange_fill_id="ex-1",
        ts=T0,
    )


class TestLegExecutionResultInvariants:
    def test_filled_outcome_valid(self) -> None:
        r = LegExecutionResult(
            leg=_leg(),
            fills=(_fill("10"),),
            outcome="filled",
            fallback_count=0,
            total_filled_qty=Decimal(10),
            total_fees_usd=Decimal("0.01"),
        )
        assert r.outcome == "filled"

    def test_failed_outcome_requires_error_message(self) -> None:
        with pytest.raises(ValueError, match="requires error message"):
            LegExecutionResult(
                leg=_leg(),
                fills=(),
                outcome="failed",
                fallback_count=0,
                total_filled_qty=Decimal(0),
                total_fees_usd=Decimal(0),
                error=None,
            )

    def test_failed_outcome_with_error_ok(self) -> None:
        r = LegExecutionResult(
            leg=_leg(),
            fills=(),
            outcome="failed",
            fallback_count=0,
            total_filled_qty=Decimal(0),
            total_fees_usd=Decimal(0),
            error="exchange unavailable",
        )
        assert r.outcome == "failed"
        assert r.error == "exchange unavailable"

    def test_negative_total_filled_qty_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            LegExecutionResult(
                leg=_leg(),
                fills=(),
                outcome="filled",
                fallback_count=0,
                total_filled_qty=Decimal(-1),
                total_fees_usd=Decimal(0),
            )

    def test_negative_fallback_count_rejected(self) -> None:
        with pytest.raises(ValueError, match=r"fallback_count.*non-negative"):
            LegExecutionResult(
                leg=_leg(),
                fills=(),
                outcome="filled",
                fallback_count=-1,
                total_filled_qty=Decimal(0),
                total_fees_usd=Decimal(0),
            )

    def test_partial_outcome_with_zero_filled_allowed(self) -> None:
        # Edge: timeout hit, fallback also failed, no fills at all.
        r = LegExecutionResult(
            leg=_leg(),
            fills=(),
            outcome="partially_filled",
            fallback_count=1,
            total_filled_qty=Decimal(0),
            total_fees_usd=Decimal(0),
        )
        assert r.outcome == "partially_filled"


class TestExecutorPortShape:
    """The Protocol should remain minimal - two async methods only."""

    def test_protocol_has_execute_leg_and_paired(self) -> None:
        method_names = {name for name in dir(ExecutorPort) if not name.startswith("_")}
        assert method_names == {"execute_leg", "execute_paired"}
