"""The lot grid is checked before a top-up can be requested."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bot.application.services.tick_orchestrator import TickOrchestrator
from bot.domain.entities.opportunity import ScoredOpportunity
from bot.domain.services.position_sizer import PositionSizer
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.percentages import Ratio
from bot.domain.value_objects.symbol_filters import SymbolFilters
from bot.tests.unit.domain.entities._builders import make_pair, make_pair_stats


AT = datetime(2026, 9, 19, 14, 0, tzinfo=UTC)


def _opp(price: str = "0.0635") -> ScoredOpportunity:
    return ScoredOpportunity(
        stats=make_pair_stats(
            symbol="AKEUSDT",
            pair=make_pair(long_ex="htx", short_ex="aster"),
            long_price=price,
            short_price=price,
        ),
        score=Ratio.from_fraction("0.628"),
        persistence_score=Ratio.zero(),
        breakeven_score=Ratio.zero(),
        magnitude_score=Ratio.zero(),
        streak_score=Ratio.zero(),
        entry_penalty=Ratio.zero(),
        breakeven_hours=Decimal(7),
        expected_daily_funding=Money(Decimal(1)),
        ev_funding_usd=Decimal("2.51"),
        ev_fees_usd=Decimal("0.51"),
    )


class _Filters:
    def __init__(self, by_venue: dict[str, SymbolFilters | None]) -> None:
        self.by_venue = by_venue

    def get(self, exchange, symbol):
        return self.by_venue.get(exchange.name)


class _Recorder:
    def __init__(self) -> None:
        self.rows: list = []

    async def record(self, rejection) -> None:
        self.rows.append(rejection)


def _orchestrator(filters: _Filters | None, recorder: _Recorder | None = None) -> TickOrchestrator:
    orch = object.__new__(TickOrchestrator)
    orch._settings = SimpleNamespace(
        position_size_usd=Decimal(300),
        basis_range_size_start_pct=None,
        basis_range_size_end_pct=None,
    )
    orch._basis_range_reader = None
    orch._sizer = PositionSizer()
    orch._symbol_filters = filters
    orch._rejection_recorder = recorder
    orch._lot_unreachable_journaled = set()
    return orch


# htx prices that contract in tokens: 1M floor, 1k step.
_HTX_MEMECOIN = SymbolFilters(
    min_qty=Decimal(1_000_000),
    step_size=Decimal(1_000),
    max_qty=Decimal(200_000_000),
    min_notional=Decimal(0),
    price_tick=Decimal("0.000001"),
    tradable=True,
)
# No constraint at all - zero reads as "unknown" throughout SymbolFilters.
_NO_LIMITS = SymbolFilters(
    min_qty=Decimal(0),
    step_size=Decimal(0),
    max_qty=Decimal(0),
    min_notional=Decimal(0),
    price_tick=Decimal("0.01"),
    tradable=True,
)
_PERMISSIVE = SymbolFilters(
    min_qty=Decimal(1),
    step_size=Decimal(1),
    max_qty=Decimal(200_000_000),
    min_notional=Decimal(0),
    price_tick=Decimal("0.000001"),
    tradable=True,
)


class TestLotReachability:
    def test_a_leg_the_grid_cannot_express_is_refused(self) -> None:
        orch = _orchestrator(_Filters({"htx": _HTX_MEMECOIN, "aster": _PERMISSIVE}))

        detail = orch._lot_unreachable(_opp())

        assert detail is not None
        assert "min_qty 1000000" in detail

    def test_a_grid_the_position_fits_is_allowed(self) -> None:
        orch = _orchestrator(_Filters({"htx": _PERMISSIVE, "aster": _PERMISSIVE}))

        assert orch._lot_unreachable(_opp()) is None

    def test_an_unknown_grid_never_blocks(self) -> None:
        """A missing filter is no opinion: the open path still refuses a candidate it cannot size, and
        blocking here on absent data would drop tradable pairs on a loader hiccup.
        """
        assert _orchestrator(_Filters({"htx": None, "aster": _PERMISSIVE}))._lot_unreachable(_opp()) is None
        assert _orchestrator(None)._lot_unreachable(_opp()) is None

    def test_a_zeroed_size_multiplier_is_not_a_lot_problem(self) -> None:
        """The basis-range gate skips such a candidate a few lines below; sizing on a zero multiplier
        would refuse it for the wrong reason.
        """
        orch = _orchestrator(_Filters({"htx": _HTX_MEMECOIN, "aster": _PERMISSIVE}))
        orch._settings = SimpleNamespace(
            position_size_usd=Decimal(300),
            basis_range_size_start_pct=Decimal("0.1"),
            basis_range_size_end_pct=Decimal("0.2"),
        )
        orch._basis_range_reader = SimpleNamespace(
            basis_range_24h_pct=lambda **_: Decimal("9.9"),  # far past the end of the ramp
        )

        assert orch._compute_size_multiplier(_opp()) == 0
        assert orch._lot_unreachable(_opp()) is None

    @pytest.mark.asyncio
    async def test_without_a_recorder_the_skip_still_happens(self) -> None:
        await _orchestrator(_Filters({}))._journal_lot_unreachable(_opp(), "detail", AT)

    @pytest.mark.asyncio
    async def test_the_refusal_is_journalled_once_an_hour(self) -> None:
        recorder = _Recorder()
        orch = _orchestrator(_Filters({"htx": _HTX_MEMECOIN, "aster": _PERMISSIVE}), recorder)

        for _ in range(5):
            await orch._journal_lot_unreachable(_opp(), "detail", AT)
        await orch._journal_lot_unreachable(_opp(), "detail", AT.replace(hour=15))

        assert len(recorder.rows) == 2
        assert recorder.rows[0].rejection == "quantity_too_small"
        assert recorder.rows[0].symbol == "AKEUSDT"


class TestTheGateInTheOpenLoop:
    """Through `execute()`, so the skip is observed as behaviour and not as a predicate: the candidate
    must not open and must leave one row.
    """

    @pytest.mark.asyncio
    async def test_a_candidate_the_grid_refuses_never_reaches_the_open_path(self) -> None:
        from bot.tests.unit.application.services.test_max_per_exchange import (
            ASTER,
            BINANCE,
            SYM_C,
            _build_orchestrator,
            _setup_symbol,
        )

        recorder = _Recorder()
        orchestrator, positions, rates, gateways = _build_orchestrator(
            symbol_filters=_Filters({ASTER.name: _HTX_MEMECOIN, BINANCE.name: _NO_LIMITS}),
            rejection_recorder=recorder,
        )
        _setup_symbol(symbol=SYM_C, rates=rates, gateways=gateways)

        report = await orchestrator.execute(tick_num=1)

        assert report.opened_count == 0
        assert await positions.list_open() == []
        assert [r.rejection for r in recorder.rows] == ["quantity_too_small"]

    @pytest.mark.asyncio
    async def test_the_same_candidate_opens_when_the_grid_allows_it(self) -> None:
        """The control: without the impossible floor the tick opens, so the test above is pinning the
        gate and not a broken fixture.
        """
        from bot.tests.unit.application.services.test_max_per_exchange import (
            ASTER,
            BINANCE,
            SYM_C,
            _build_orchestrator,
            _setup_symbol,
        )

        orchestrator, _positions, rates, gateways = _build_orchestrator(
            symbol_filters=_Filters({ASTER.name: _NO_LIMITS, BINANCE.name: _NO_LIMITS}),
        )
        _setup_symbol(symbol=SYM_C, rates=rates, gateways=gateways)

        report = await orchestrator.execute(tick_num=1)

        assert report.opened_count == 1


def test_the_lot_gate_runs_before_anything_that_moves_money() -> None:
    """The whole point of the check is its POSITION in the open loop."""
    import ast
    import inspect

    from bot.application.services import tick_orchestrator as module

    tree = ast.parse(inspect.getsource(module))
    phase = next(
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef | ast.FunctionDef) and n.name == "_phase_open"
    )
    # By source line, not by walk order: ast.walk is breadth-first, and these
    # calls sit at different nesting depths.
    at = {}
    for n in ast.walk(phase):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            at.setdefault(n.func.attr, n.lineno)
    assert at["_lot_unreachable"] < at["_journal_unsafe_margin"]
    assert at["_lot_unreachable"] < at["request_funding_for_venues"]
