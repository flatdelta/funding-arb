from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
import structlog.testing

from bot.application.dto.balance import Balance
from bot.application.use_cases.margin_monitor import MarginMonitorUseCase
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange
from bot.tests.unit.application._fakes.ports import FakeExchangeGateway


ANCHOR = datetime(2026, 4, 22, 12, 0, tzinfo=UTC)


def _make_balance(total: str, used: str) -> Balance:
    return Balance(
        exchange=Exchange("x"),
        total_equity=Money(Decimal(total)),
        used_margin=Money(Decimal(used)),
        free_margin=Money(Decimal(total) - Decimal(used)),
        timestamp=ANCHOR,
    )


def _gateways(**bals) -> dict:
    """Build gateway dict with pre-set balances per exchange."""
    gws = {}
    for ex_name, bal in bals.items():
        gw = FakeExchangeGateway(exchange_name=Exchange(ex_name))
        gw.balance = bal
        gws[Exchange(ex_name)] = gw
    return gws


# Ratio-based safety


class TestRatioGuard:
    @pytest.mark.asyncio
    async def test_all_safe_when_ratios_below_threshold(self) -> None:
        monitor = MarginMonitorUseCase(
            gateways=_gateways(
                binance=_make_balance("1000", "500"),  # ratio 0.5
                okx=_make_balance("2000", "600"),  # ratio 0.3
            ),
            max_margin_ratio=Decimal("0.75"),
        )
        check = await monitor.check()
        assert check.all_safe
        assert check.worst_ratio == Decimal("0.5")
        assert check.blocking_reasons == []

    @pytest.mark.asyncio
    async def test_one_exchange_over_threshold_blocks(self) -> None:
        monitor = MarginMonitorUseCase(
            gateways=_gateways(
                binance=_make_balance("1000", "800"),  # ratio 0.8 (> 0.75)
                okx=_make_balance("2000", "500"),  # ratio 0.25
            ),
            max_margin_ratio=Decimal("0.75"),
        )
        check = await monitor.check()
        assert not check.all_safe
        assert check.worst_ratio == Decimal("0.8")
        assert len(check.blocking_reasons) == 1
        assert "binance" in check.blocking_reasons[0]

    @pytest.mark.asyncio
    async def test_ratio_exactly_at_threshold_is_safe(self) -> None:
        monitor = MarginMonitorUseCase(
            gateways=_gateways(binance=_make_balance("1000", "750")),
            max_margin_ratio=Decimal("0.75"),
        )
        check = await monitor.check()
        assert check.all_safe  # equal-to-threshold passes


# Absolute free-equity floor


class TestMinFreeEquity:
    @pytest.mark.asyncio
    async def test_below_floor_unsafe_even_if_ratio_ok(self) -> None:
        monitor = MarginMonitorUseCase(
            gateways=_gateways(binance=_make_balance("100", "5")),
            max_margin_ratio=Decimal("0.75"),
            min_free_equity=Decimal("100"),
        )
        check = await monitor.check()
        assert not check.all_safe
        assert "free_margin" in check.blocking_reasons[0]

    @pytest.mark.asyncio
    async def test_above_floor_safe(self) -> None:
        monitor = MarginMonitorUseCase(
            gateways=_gateways(binance=_make_balance("10000", "5000")),
            max_margin_ratio=Decimal("0.75"),
            min_free_equity=Decimal("100"),
        )
        check = await monitor.check()
        assert check.all_safe


# Fetch failure = unsafe


class TestFetchFailure:
    @pytest.mark.asyncio
    async def test_fetch_balance_exception_marks_unsafe(self) -> None:
        gw = FakeExchangeGateway(exchange_name=Exchange("binance"))

        # override fetch_balance to raise
        async def _fail():
            raise TimeoutError("net")

        gw.fetch_balance = _fail  # type: ignore[method-assign]

        monitor = MarginMonitorUseCase(
            gateways={Exchange("binance"): gw},
            max_margin_ratio=Decimal("0.75"),
        )
        check = await monitor.check()
        assert not check.all_safe
        assert "fetch_balance failed" in check.blocking_reasons[0]
        # balance is None on the failed status
        assert check.per_exchange[0].balance is None

    @pytest.mark.asyncio
    async def test_credential_rejection_is_its_own_reason(self) -> None:
        """A venue REFUSING our credential is not a venue we failed to reach."""

        class _RefusedError(Exception):
            is_credential_rejection = True

        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))

        async def _fail():
            raise _RefusedError("Aster error -1000: No agent found")

        gw.fetch_balance = _fail  # type: ignore[method-assign]

        monitor = MarginMonitorUseCase(
            gateways={Exchange("aster"): gw},
            max_margin_ratio=Decimal("0.75"),
        )
        with structlog.testing.capture_logs() as logs:
            check = await monitor.check()

        assert not check.all_safe
        assert "venue credential rejected" in check.blocking_reasons[0]
        assert [e["event"] for e in logs if e["event"] == "venue_credential_rejected"]
        assert not [e for e in logs if e["event"] == "fetch_balance_failed"]

    @pytest.mark.asyncio
    async def test_a_plain_failure_is_still_a_plain_failure(self) -> None:
        gw = FakeExchangeGateway(exchange_name=Exchange("aster"))

        async def _fail():
            raise TimeoutError("net")

        gw.fetch_balance = _fail  # type: ignore[method-assign]

        monitor = MarginMonitorUseCase(gateways={Exchange("aster"): gw}, max_margin_ratio=Decimal("0.75"))
        with structlog.testing.capture_logs() as logs:
            await monitor.check()

        assert [e for e in logs if e["event"] == "fetch_balance_failed"]
        assert not [e for e in logs if e["event"] == "venue_credential_rejected"]


# for_exchanges subset


class TestForExchangesFilter:
    @pytest.mark.asyncio
    async def test_subset_only_includes_requested_exchanges(self) -> None:
        monitor = MarginMonitorUseCase(
            gateways=_gateways(
                binance=_make_balance("1000", "800"),  # unsafe
                okx=_make_balance("1000", "100"),  # safe
                aster=_make_balance("1000", "900"),  # unsafe
            ),
            max_margin_ratio=Decimal("0.75"),
        )
        check = await monitor.check()
        assert not check.all_safe  # 2 unsafe

        # Caller only uses okx + aster pair - filter should exclude binance
        pair_check = check.for_exchanges([Exchange("okx"), Exchange("aster")])
        assert len(pair_check.per_exchange) == 2
        assert not pair_check.all_safe  # aster still unsafe

        # Caller only uses okx - fully safe
        okx_only = check.for_exchanges([Exchange("okx")])
        assert okx_only.all_safe


# Empty gateway set


class TestEmptyGateways:
    @pytest.mark.asyncio
    async def test_no_gateways_is_vacuously_safe(self) -> None:
        monitor = MarginMonitorUseCase(gateways={}, max_margin_ratio=Decimal("0.75"))
        check = await monitor.check()
        assert check.all_safe
        assert check.worst_ratio == Decimal(0)
