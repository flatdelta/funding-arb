"""Each tick says what the scan left out and what stopped the candidates."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from bot.application.use_cases.margin_monitor import MarginCheck, MarginStatus
from bot.tests.unit.application.services.test_max_per_exchange import (
    ANCHOR,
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
from shared.json_contracts import EntryScanSnapshot


class _Writer:
    def __init__(self) -> None:
        self.scans: list[EntryScanSnapshot] = []

    def write(self, snapshot: EntryScanSnapshot) -> None:
        self.scans.append(snapshot)


class _Margin:
    async def check(self) -> MarginCheck:
        return MarginCheck(
            per_exchange=[
                MarginStatus(exchange=venue, balance=None, ratio=Decimal(0), safe=venue != OKX)
                for venue in (ASTER, BINANCE, OKX)
            ]
        )


def _bot(**kwargs):
    orchestrator, positions, rates, gateways = _build_orchestrator(**kwargs)
    writer = _Writer()
    orchestrator._entry_scan_writer = writer

    def candidate(symbol, *venues) -> None:
        _setup_symbol(symbol=symbol, rates=rates, gateways=gateways, exchanges=venues or (ASTER, BINANCE))

    return orchestrator, positions, candidate, writer


def _outcomes(scan: EntryScanSnapshot) -> dict[str, tuple[str, tuple[str, ...]]]:
    return {c.symbol: (c.outcome, c.venues) for c in scan.candidates}


@pytest.mark.asyncio
async def test_opened_held_and_starved_candidates_are_told_apart() -> None:
    bot, positions, candidate, writer = _bot(max_positions=5)
    bot._margin_monitor_uc = _Margin()
    await positions.save(_make_open_position(symbol=SYM_A))
    candidate(SYM_A)
    candidate(SYM_B, ASTER, OKX)
    candidate(SYM_C)

    await bot.execute(tick_num=1)

    [scan] = writer.scans
    assert _outcomes(scan) == {
        str(SYM_A): ("already_held", ()),
        str(SYM_B): ("unsafe_margin", ("okx",)),
        str(SYM_C): ("opened", ()),
    }
    assert (scan.holding, scan.max_positions) == (2, 5)
    # Every combination is either left out for a reason or a candidate.
    assert sum(scan.dropped.values()) + len(scan.candidates) == scan.coins * scan.venue_pairs


@pytest.mark.asyncio
async def test_a_full_book_and_a_venue_at_its_limit() -> None:
    bot, positions, candidate, writer = _bot(max_positions=1)
    await positions.save(_make_open_position(symbol=SYM_A))
    candidate(SYM_B)
    await bot.execute(tick_num=1)
    assert _outcomes(writer.scans[-1]) == {str(SYM_B): ("max_positions_reached", ())}

    bot, positions, candidate, writer = _bot(max_per_exchange=1)
    await positions.save(_make_open_position(symbol=SYM_A))
    candidate(SYM_B)
    await bot.execute(tick_num=1)
    assert _outcomes(writer.scans[-1]) == {str(SYM_B): ("max_per_exchange", ("aster",))}


@pytest.mark.asyncio
async def test_rules_about_the_pair_itself() -> None:
    bot, _, candidate, writer = _bot()
    candidate(SYM_A)
    candidate(SYM_B)
    candidate(SYM_C)
    now = bot._clock_now()
    bot._cooldowns[str(SYM_A)] = now + timedelta(hours=1)
    bot._open_rejected_until[(str(SYM_B), "aster", "binance")] = now + timedelta(hours=1)
    bot._lot_unreachable = lambda opp: "one lot is worth more" if opp.symbol == SYM_C else None

    await bot.execute(tick_num=1)

    assert _outcomes(writer.scans[-1]) == {
        str(SYM_A): ("closed_recently", ()),
        str(SYM_B): ("venue_refused_recently", ()),
        str(SYM_C): ("quantity_too_small", ()),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setting", "outcome"),
    [
        ({"min_entry_score": Decimal(1)}, "score_too_low"),
        ({"min_expected_net_usd": Decimal(10**6)}, "expected_net_too_low"),
    ],
)
async def test_a_candidate_under_an_entry_floor(setting: dict[str, Decimal], outcome: str) -> None:
    bot, _, candidate, writer = _bot()
    bot._settings = replace(bot._settings, **setting)
    candidate(SYM_A)
    await bot.execute(tick_num=1)
    assert _outcomes(writer.scans[-1]) == {str(SYM_A): (outcome, ())}


@pytest.mark.asyncio
async def test_a_scan_without_candidates_still_reports() -> None:
    bot, _, _, writer = _bot()
    await bot.execute(tick_num=1)
    [scan] = writer.scans
    assert scan.candidates == ()
    assert scan.ts > ANCHOR.isoformat()  # stamped when the tick began


@pytest.mark.asyncio
async def test_a_stop_leaves_the_rest_not_reached() -> None:
    bot, _, candidate, writer = _bot()
    candidate(SYM_A)
    phase_open = bot._phase_open

    async def stopped_on_the_way(*args) -> None:
        bot.stop.request()
        await phase_open(*args)

    bot._phase_open = stopped_on_the_way
    await bot.execute(tick_num=1)
    assert _outcomes(writer.scans[-1]) == {str(SYM_A): ("not_reached", ())}
