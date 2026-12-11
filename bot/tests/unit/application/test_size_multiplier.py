"""Unit tests for TickOrchestrator._compute_size_multiplier."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol


class _StubBasisRangeReader:
    def __init__(self, value: Decimal | None) -> None:
        self._value = value
        self.calls = 0

    def basis_range_24h_pct(self, **kwargs: Any) -> Decimal | None:
        self.calls += 1
        return self._value


def _make_orchestrator(*, start: Decimal | None, end: Decimal | None, reader_value: Decimal | None):
    """Build a TickOrchestrator stub exposing only _compute_size_multiplier."""
    from bot.application.services.tick_orchestrator import TickOrchestrator

    class _StubSettings:
        def __init__(self, start_, end_):
            self.basis_range_size_start_pct = start_
            self.basis_range_size_end_pct = end_

    inst = TickOrchestrator.__new__(TickOrchestrator)
    inst._settings = _StubSettings(start, end)
    inst._basis_range_reader = (
        _StubBasisRangeReader(reader_value) if reader_value is not None else _StubBasisRangeReader(None)
    )
    return inst


def _make_opp() -> ScoredOpportunity:
    """Minimal ScoredOpportunity for testing - only symbol/pair are read."""
    sym = Symbol("XUSDT")
    pair = ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )
    # ScoredOpportunity needs symbol+pair via its stats; we use SimpleNamespace
    # to fake just enough of the structure.
    from types import SimpleNamespace

    return SimpleNamespace(symbol=sym, pair=pair)  # type: ignore[return-value]


class TestSizeMultiplier:
    def test_returns_one_when_thresholds_disabled(self) -> None:
        orch = _make_orchestrator(start=None, end=None, reader_value=Decimal(5))
        result = orch._compute_size_multiplier(_make_opp())
        assert result == Decimal(1)

    def test_returns_one_when_end_le_start(self) -> None:
        orch = _make_orchestrator(start=Decimal(10), end=Decimal(5), reader_value=Decimal(7))
        assert orch._compute_size_multiplier(_make_opp()) == Decimal(1)

    def test_returns_one_when_no_data(self) -> None:
        orch = _make_orchestrator(start=Decimal("3.5"), end=Decimal("9.5"), reader_value=None)
        assert orch._compute_size_multiplier(_make_opp()) == Decimal(1)

    def test_full_size_below_start(self) -> None:
        orch = _make_orchestrator(start=Decimal("3.5"), end=Decimal("9.5"), reader_value=Decimal(2))
        assert orch._compute_size_multiplier(_make_opp()) == Decimal(1)

    def test_zero_size_above_end(self) -> None:
        orch = _make_orchestrator(start=Decimal("3.5"), end=Decimal("9.5"), reader_value=Decimal(10))
        assert orch._compute_size_multiplier(_make_opp()) == Decimal(0)

    def test_linear_ramp_at_midpoint(self) -> None:
        orch = _make_orchestrator(start=Decimal("3.5"), end=Decimal("9.5"), reader_value=Decimal("6.5"))
        # midpoint should give 0.5
        assert orch._compute_size_multiplier(_make_opp()) == Decimal("0.5")

    def test_linear_ramp_at_quarter(self) -> None:
        orch = _make_orchestrator(start=Decimal("3.5"), end=Decimal("9.5"), reader_value=Decimal(5))
        # at range=5: (9.5-5)/(9.5-3.5) = 4.5/6 = 0.75
        result = orch._compute_size_multiplier(_make_opp())
        assert result == Decimal("0.75")

    def test_returns_one_when_reader_missing(self) -> None:
        orch = _make_orchestrator(start=Decimal("3.5"), end=Decimal("9.5"), reader_value=Decimal(7))
        orch._basis_range_reader = None
        assert orch._compute_size_multiplier(_make_opp()) == Decimal(1)
