"""Tests for MonitorPositionLegsUseCase."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.application.use_cases.monitor_position_legs import MonitorPositionLegsUseCase
from bot.application.use_cases.reconcile_startup import ExchangePositionChecker, LegProbe
from bot.domain.entities.position import LegFill, Position
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.tests.unit.application._fakes.ports import FakePositionRepository


ASTER = Exchange("aster")
OKX = Exchange("okx")
NOW = datetime(2026, 6, 17, 12, 0, tzinfo=UTC)


def _pair() -> ExchangePair:
    return ExchangePair(long_exchange=ASTER, short_exchange=OKX, dex_side=ExchangeKind.DEX)


def _open_position(sym: str = "BTCUSDT") -> Position:
    pos = Position.new(symbol=Symbol(sym), pair=_pair())
    pos.open(
        long_fill=LegFill(exchange="aster", side=Side.LONG, quantity=Quantity(Decimal("1")), price=Price.of("100")),
        short_fill=LegFill(exchange="okx", side=Side.SHORT, quantity=Quantity(Decimal("-1")), price=Price.of("100")),
        entry_slippage=SlippagePct.zero(),
        occurred_at=NOW,
    )
    return pos


def _make_checker(*, aster_ok: bool = True, okx_ok: bool = True) -> ExchangePositionChecker:
    checker = ExchangePositionChecker(gateways={})

    async def _probe_leg(exchange: Exchange, symbol: object) -> LegProbe:
        ok = aster_ok if exchange == ASTER else okx_ok if exchange == OKX else False
        # Historic fake semantics: not-ok means the venue said "no such symbol"
        # - the authoritative answer, not the ambiguous refusal.
        return LegProbe(quotable=ok, unknown_symbol=not ok, error=None)

    checker.probe_leg = _probe_leg  # type: ignore[assignment]
    return checker


@pytest.mark.asyncio
async def test_no_open_positions_returns_empty():
    uc = MonitorPositionLegsUseCase(positions=FakePositionRepository(), checker=_make_checker())
    assert await uc.execute() == []


@pytest.mark.asyncio
async def test_both_legs_ok_not_reported():
    repo = FakePositionRepository()
    await repo.save(_open_position())
    uc = MonitorPositionLegsUseCase(positions=repo, checker=_make_checker(aster_ok=True, okx_ok=True))
    assert await uc.execute() == []


@pytest.mark.asyncio
async def test_long_leg_vanished():
    repo = FakePositionRepository()
    await repo.save(_open_position())
    uc = MonitorPositionLegsUseCase(positions=repo, checker=_make_checker(aster_ok=False, okx_ok=True))

    vanished = await uc.execute()

    assert len(vanished) == 1
    assert vanished[0].missing_exchange == ASTER
    assert vanished[0].both_missing is False


@pytest.mark.asyncio
async def test_short_leg_vanished():
    repo = FakePositionRepository()
    await repo.save(_open_position())
    uc = MonitorPositionLegsUseCase(positions=repo, checker=_make_checker(aster_ok=True, okx_ok=False))

    vanished = await uc.execute()

    assert len(vanished) == 1
    assert vanished[0].missing_exchange == OKX
    assert vanished[0].both_missing is False


@pytest.mark.asyncio
async def test_both_legs_vanished_flagged():
    repo = FakePositionRepository()
    await repo.save(_open_position())
    uc = MonitorPositionLegsUseCase(positions=repo, checker=_make_checker(aster_ok=False, okx_ok=False))

    vanished = await uc.execute()

    assert len(vanished) == 1
    assert vanished[0].both_missing is True


class _Listing:
    """Stand-in for CcxtTradabilityChecker's three relevant answers."""

    def __init__(self, *, tradable: bool = True, listed: bool | None = None, loaded: bool = True) -> None:
        self._tradable = tradable
        self._listed = tradable if listed is None else listed
        self._loaded = loaded

    def is_tradable(self, symbol: object, exchange: Exchange) -> bool:
        return self._tradable

    def is_listed(self, symbol: object, exchange: Exchange) -> bool:
        return self._listed

    def is_loaded(self, exchange: Exchange) -> bool:
        return self._loaded


def _refusing_checker(*, error: str) -> ExchangePositionChecker:
    """A venue that refuses to quote without saying the symbol is gone."""
    checker = ExchangePositionChecker(gateways={})

    async def _probe_leg(exchange: Exchange, symbol: object) -> LegProbe:
        if exchange == ASTER:
            return LegProbe(quotable=False, unknown_symbol=False, error=error)
        return LegProbe(quotable=True, unknown_symbol=False, error=None)

    checker.probe_leg = _probe_leg  # type: ignore[assignment]
    return checker


@pytest.mark.asyncio
async def test_market_list_delisting_is_reported_without_probing():
    repo = FakePositionRepository()
    await repo.save(_open_position())
    # The probe would say "fine" - the market list is what knows better.
    uc = MonitorPositionLegsUseCase(
        positions=repo,
        checker=_make_checker(aster_ok=True, okx_ok=True),
        tradability=_Listing(tradable=False),
    )

    alarms = await uc.execute()

    assert len(alarms) == 1
    assert alarms[0].reason == "not_listed"
    assert alarms[0].missing_exchange == ASTER


@pytest.mark.asyncio
async def test_unloaded_markets_are_not_a_delisting():
    # The checker is fail-closed and answers False for an exchange whose
    # markets never loaded - paging on that would alert on a startup blip.
    repo = FakePositionRepository()
    await repo.save(_open_position())
    uc = MonitorPositionLegsUseCase(
        positions=repo,
        checker=_make_checker(aster_ok=True, okx_ok=True),
        tradability=_Listing(tradable=False, loaded=False),
    )

    assert await uc.execute() == []


@pytest.mark.asyncio
async def test_a_refusal_without_words_is_unquotable_not_vanished():
    repo = FakePositionRepository()
    await repo.save(_open_position())
    uc = MonitorPositionLegsUseCase(
        positions=repo,
        checker=_refusing_checker(error='BadRequest phemex {"code":6001,"message":"invalid argument"}'),
        tradability=_Listing(tradable=True),
    )

    alarms = await uc.execute()

    assert len(alarms) == 1
    assert alarms[0].reason == "unquotable"
    assert alarms[0].missing_exchange == ASTER
    assert "6001" in (alarms[0].detail or "")


@pytest.mark.asyncio
async def test_venue_saying_unknown_symbol_still_reads_as_vanished():
    repo = FakePositionRepository()
    await repo.save(_open_position())
    uc = MonitorPositionLegsUseCase(
        positions=repo,
        checker=_make_checker(aster_ok=False, okx_ok=True),
        tradability=_Listing(tradable=True),
    )

    alarms = await uc.execute()

    assert [a.reason for a in alarms] == ["not_listed"]


class _ListingWithoutIsListed:
    """A checker from before the is_tradable / is_listed split."""

    def is_tradable(self, symbol: object, exchange: Exchange) -> bool:
        return False

    def is_loaded(self, exchange: Exchange) -> bool:
        return True


@pytest.mark.asyncio
async def test_open_interest_cap_is_not_reported_as_a_vanished_leg():
    repo = FakePositionRepository()
    await repo.save(_open_position("ACEUSDT"))
    uc = MonitorPositionLegsUseCase(
        positions=repo,
        checker=_make_checker(aster_ok=True, okx_ok=True),
        tradability=_Listing(tradable=False, listed=True),
    )

    assert await uc.execute() == []


@pytest.mark.asyncio
async def test_a_checker_that_cannot_answer_is_listed_gives_no_verdict():
    """No is_listed() means no market-list half - never a guess from entry."""
    repo = FakePositionRepository()
    await repo.save(_open_position())
    uc = MonitorPositionLegsUseCase(
        positions=repo,
        checker=_make_checker(aster_ok=True, okx_ok=True),
        tradability=_ListingWithoutIsListed(),
    )

    assert await uc.execute() == []
