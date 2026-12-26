"""A top-up is asked for only when a slot is free to use it."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.application.ports.funding_submitter import FundingRequest
from bot.application.use_cases.margin_monitor import MarginCheck, MarginStatus
from bot.domain.value_objects.symbol import Exchange
from bot.tests.unit.application.services.test_max_per_exchange import (
    ASTER,
    BINANCE,
    OKX,
    SYM_A,
    SYM_B,
    SYM_C,
    _build_orchestrator,
    _make_open_position,
    _setup_symbol,
)


class _Submitter:
    def __init__(self) -> None:
        self.asked: list[FundingRequest] = []

    async def submit(self, request: FundingRequest) -> None:
        self.asked.append(request)


class _Margin:
    """OKX is starved, the other two venues are fine."""

    async def check(self) -> MarginCheck:
        return MarginCheck(
            per_exchange=[
                MarginStatus(exchange=venue, balance=None, ratio=Decimal(0), safe=venue != OKX)
                for venue in (ASTER, BINANCE, OKX)
            ]
        )


class _Journal:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str]] = []

    async def record(self, rejection) -> None:
        self.rows.append((rejection.symbol, rejection.rejection))


def _bot(*, max_positions: int):
    journal = _Journal()
    orchestrator, positions, rates, gateways = _build_orchestrator(
        max_positions=max_positions, rejection_recorder=journal
    )
    submitter = _Submitter()
    orchestrator._margin_monitor_uc = _Margin()
    orchestrator._open._funding = submitter
    orchestrator._open._funding_amount = Decimal(200)

    def candidate(symbol, *venues: Exchange) -> None:
        _setup_symbol(symbol=symbol, rates=rates, gateways=gateways, exchanges=venues)

    return orchestrator, positions, candidate, submitter, journal


@pytest.mark.asyncio
async def test_a_free_slot_asks_for_the_starved_leg() -> None:
    bot, positions, candidate, submitter, _ = _bot(max_positions=2)
    await positions.save(_make_open_position(symbol=SYM_A))
    candidate(SYM_B, ASTER, OKX)

    await bot.execute(tick_num=1)

    assert [r.dest_exchange for r in submitter.asked] == [OKX]


@pytest.mark.asyncio
async def test_a_full_book_asks_for_nothing_and_still_journals_the_demand() -> None:
    bot, positions, candidate, submitter, journal = _bot(max_positions=1)
    await positions.save(_make_open_position(symbol=SYM_A))
    candidate(SYM_B, ASTER, OKX)

    await bot.execute(tick_num=1)

    assert submitter.asked == []
    assert (str(SYM_B), "unsafe_margin") in journal.rows


@pytest.mark.asyncio
async def test_the_slot_taken_in_this_very_tick_counts() -> None:
    bot, positions, candidate, submitter, _ = _bot(max_positions=2)
    await positions.save(_make_open_position(symbol=SYM_A))
    candidate(SYM_B, ASTER, OKX)
    candidate(SYM_C, ASTER, BINANCE)

    report = await bot.execute(tick_num=1)

    assert [o.symbol for o in report.opened] == [SYM_C]
    assert submitter.asked == []
