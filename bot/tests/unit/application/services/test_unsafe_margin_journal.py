"""The demand for a top-up has to outlive the log line."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.ports.entry_rejection_recorder import EntryRejection
from bot.application.services.tick_orchestrator import TickOrchestrator
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.tests.unit.domain.entities._builders import make_pair_stats


AT = datetime(2026, 9, 13, 12, 30, tzinfo=UTC)


class _Recorder:
    def __init__(self) -> None:
        self.rows: list[EntryRejection] = []

    async def record(self, rejection: EntryRejection) -> None:
        self.rows.append(rejection)


def _opp():
    from dataclasses import replace

    from bot.domain.entities.opportunity import ScoredOpportunity
    from bot.domain.value_objects.money import Money
    from bot.domain.value_objects.percentages import Ratio, SlippagePct

    stats = replace(
        make_pair_stats(),
        symbol=Symbol("ONGUSDT"),
        pair=ExchangePair(
            long_exchange=Exchange("aster"),
            short_exchange=Exchange("kucoin"),
            dex_side=ExchangeKind.DEX,
        ),
        entry_basis=SlippagePct.from_percent("-0.12"),
    )
    return ScoredOpportunity(
        stats=stats,
        score=Ratio.from_fraction("0.61"),
        persistence_score=Ratio.zero(),
        breakeven_score=Ratio.zero(),
        magnitude_score=Ratio.zero(),
        streak_score=Ratio.zero(),
        entry_penalty=Ratio.zero(),
        breakeven_hours=Decimal(9),
        expected_daily_funding=Money(Decimal(1)),
    )


def _orchestrator(recorder: _Recorder) -> TickOrchestrator:
    orch = object.__new__(TickOrchestrator)
    orch._rejection_recorder = recorder
    orch._unsafe_margin_journaled = set()
    return orch


class TestUnsafeMarginJournal:
    @pytest.mark.asyncio
    async def test_a_starved_venue_leaves_a_row_naming_it(self) -> None:
        recorder = _Recorder()

        await _orchestrator(recorder)._journal_unsafe_margin(_opp(), ["kucoin"], AT)

        assert len(recorder.rows) == 1
        row = recorder.rows[0]
        assert row.rejection == "unsafe_margin"
        assert row.detail == "kucoin"  # WHICH leg was starved, not just that one was
        assert row.symbol == "ONGUSDT"
        assert row.score == Decimal("0.61")

    @pytest.mark.asyncio
    async def test_both_legs_starved_leave_a_row_each(self) -> None:
        recorder = _Recorder()

        await _orchestrator(recorder)._journal_unsafe_margin(_opp(), ["aster", "kucoin"], AT)

        assert {r.detail for r in recorder.rows} == {"aster", "kucoin"}

    @pytest.mark.asyncio
    async def test_the_same_hour_is_journalled_once_but_the_next_hour_is_not(self) -> None:
        """A starved venue is skipped on every tick -- 121 times in one live window."""
        recorder = _Recorder()
        orch = _orchestrator(recorder)

        for minute in (0, 5, 10):
            await orch._journal_unsafe_margin(_opp(), ["kucoin"], AT + timedelta(minutes=minute))
        await orch._journal_unsafe_margin(_opp(), ["kucoin"], AT + timedelta(hours=1))

        assert len(recorder.rows) == 2

    @pytest.mark.asyncio
    async def test_no_recorder_is_not_an_error(self) -> None:
        orch = _orchestrator(None)  # type: ignore[arg-type]
        await orch._journal_unsafe_margin(_opp(), ["kucoin"], AT)
