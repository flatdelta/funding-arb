from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from bot.application.use_cases.reconcile_startup import (
    ExchangePositionChecker,
    MatchStatus,
    StartupReconciler,
)
from bot.domain.entities.position import LegFill, Position
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.tests.unit.application._fakes.ports import (
    FakeNotifier,
    FakePositionRepository,
)


# Helpers

ASTER = Exchange("aster")
OKX = Exchange("okx")
NOW = datetime(2026, 4, 19, 12, 0, tzinfo=UTC)


def _pair() -> ExchangePair:
    return ExchangePair(long_exchange=ASTER, short_exchange=OKX, dex_side=ExchangeKind.DEX)


def _open_position(sym: str = "BTCUSDT") -> Position:
    """Create an OPEN position for testing."""
    pos = Position.new(symbol=Symbol(sym), pair=_pair())
    pos.open(
        long_fill=LegFill(exchange="aster", side=Side.LONG, quantity=Quantity(Decimal("1")), price=Price.of("100")),
        short_fill=LegFill(exchange="okx", side=Side.SHORT, quantity=Quantity(Decimal("-1")), price=Price.of("100")),
        entry_slippage=SlippagePct.zero(),
        occurred_at=NOW,
    )
    return pos


def _make_checker(
    *,
    aster_ok: bool = True,
    okx_ok: bool = True,
) -> ExchangePositionChecker:
    """Build a checker where leg_exists returns predetermined values."""

    checker = ExchangePositionChecker(gateways={})

    async def _leg_exists(exchange: Exchange, symbol: object) -> bool:
        if exchange == ASTER:
            return aster_ok
        if exchange == OKX:
            return okx_ok
        return False

    checker.leg_exists = _leg_exists  # type: ignore[assignment]
    return checker


# Tests


@pytest.mark.asyncio
async def test_no_open_positions():
    repo = FakePositionRepository()
    notifier = FakeNotifier()
    checker = _make_checker()

    reconciler = StartupReconciler(positions=repo, checker=checker, notifier=notifier)
    report = await reconciler.reconcile()

    assert report.all_matched
    assert len(report.matches) == 0


@pytest.mark.asyncio
async def test_all_matched():
    repo = FakePositionRepository()
    pos = _open_position()
    await repo.save(pos)
    notifier = FakeNotifier()
    checker = _make_checker(aster_ok=True, okx_ok=True)

    reconciler = StartupReconciler(positions=repo, checker=checker, notifier=notifier)
    report = await reconciler.reconcile()

    assert report.all_matched
    assert report.matched_count == 1
    assert report.orphan_count == 0
    assert report.ghost_count == 0
    assert len(notifier.sent) == 1
    assert notifier.sent[0][0].value == "info"


@pytest.mark.asyncio
async def test_orphan_long_missing():
    repo = FakePositionRepository()
    pos = _open_position()
    await repo.save(pos)
    notifier = FakeNotifier()
    checker = _make_checker(aster_ok=False, okx_ok=True)

    reconciler = StartupReconciler(positions=repo, checker=checker, notifier=notifier)
    report = await reconciler.reconcile()

    assert not report.all_matched
    assert report.orphan_count == 1
    assert report.matches[0].status is MatchStatus.ORPHAN
    assert not report.matches[0].long_exchange_ok
    assert report.matches[0].short_exchange_ok
    # Error severity for mismatches
    assert notifier.sent[0][0].value == "error"


@pytest.mark.asyncio
async def test_ghost_both_missing():
    repo = FakePositionRepository()
    pos = _open_position()
    await repo.save(pos)
    notifier = FakeNotifier()
    checker = _make_checker(aster_ok=False, okx_ok=False)

    reconciler = StartupReconciler(positions=repo, checker=checker, notifier=notifier)
    report = await reconciler.reconcile()

    assert not report.all_matched
    assert report.ghost_count == 1
    assert report.matches[0].status is MatchStatus.GHOST


@pytest.mark.asyncio
async def test_mixed_positions():
    repo = FakePositionRepository()
    pos1 = _open_position("BTCUSDT")
    pos2 = _open_position("ETHUSDT")
    await repo.save(pos1)
    await repo.save(pos2)
    notifier = FakeNotifier()

    # pos1 matched, pos2 orphan
    checker = ExchangePositionChecker(gateways={})
    call_count = {"n": 0}

    async def _leg_exists(exchange: Exchange, symbol: object) -> bool:
        call_count["n"] += 1
        return not (str(symbol) == "ETHUSDT" and exchange == ASTER)

    checker.leg_exists = _leg_exists  # type: ignore[assignment]

    reconciler = StartupReconciler(positions=repo, checker=checker, notifier=notifier)
    report = await reconciler.reconcile()

    assert report.matched_count == 1
    assert report.orphan_count == 1
    assert not report.all_matched


@pytest.mark.asyncio
async def test_summary_text():
    repo = FakePositionRepository()
    pos = _open_position()
    await repo.save(pos)
    notifier = FakeNotifier()
    checker = _make_checker(aster_ok=True, okx_ok=True)

    reconciler = StartupReconciler(positions=repo, checker=checker, notifier=notifier)
    report = await reconciler.reconcile()

    summary = report.summary()
    assert "1 position(s)" in summary
    assert "MATCHED: 1" in summary


class TestLegProbeDistinguishesAbsenceFromUnavailability:
    @pytest.mark.asyncio
    async def test_a_timeout_does_not_read_as_a_vanished_leg(self) -> None:
        gw = AsyncMock()
        gw.get_quote = AsyncMock(side_effect=TimeoutError("read timeout"))
        checker = ExchangePositionChecker({Exchange("extended"): gw})

        assert await checker.leg_exists(Exchange("extended"), Symbol("ARCUSDT")) is True

    @pytest.mark.asyncio
    async def test_an_unknown_symbol_does_read_as_a_vanished_leg(self) -> None:
        # Named exactly as ccxt names it - the classifier matches on the class
        # name, so an "Error" suffix here would test nothing.
        class BadSymbol(Exception):  # noqa: N818
            pass

        gw = AsyncMock()
        gw.get_quote = AsyncMock(side_effect=BadSymbol("extended does not have market symbol ARCUSDT"))
        checker = ExchangePositionChecker({Exchange("extended"): gw})

        assert await checker.leg_exists(Exchange("extended"), Symbol("ARCUSDT")) is False

    @pytest.mark.asyncio
    async def test_the_venue_wording_is_enough_even_from_a_plain_error(self) -> None:
        gw = AsyncMock()
        gw.get_quote = AsyncMock(side_effect=RuntimeError("okx does not have market symbol FOOUSDT"))
        checker = ExchangePositionChecker({Exchange("okx"): gw})

        assert await checker.leg_exists(Exchange("okx"), Symbol("FOOUSDT")) is False

    @pytest.mark.asyncio
    async def test_the_reason_is_logged_so_the_next_one_is_diagnosable(self) -> None:
        # The previous failure left no trace but the alert itself.
        import structlog

        gw = AsyncMock()
        gw.get_quote = AsyncMock(side_effect=TimeoutError("read timeout"))
        checker = ExchangePositionChecker({Exchange("extended"): gw})

        with structlog.testing.capture_logs() as logs:
            await checker.leg_exists(Exchange("extended"), Symbol("ARCUSDT"))

        entry = next(e for e in logs if e.get("event") == "leg_probe_failed")
        assert entry["exc_type"] == "TimeoutError"
        assert entry["reads_as_delisting"] is False

    @pytest.mark.asyncio
    async def test_a_missing_gateway_is_still_a_miss(self) -> None:
        checker = ExchangePositionChecker({})

        assert await checker.leg_exists(Exchange("extended"), Symbol("ARCUSDT")) is False
