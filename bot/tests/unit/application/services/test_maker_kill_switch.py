from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.ports.order_fill_repository import MakerExecutionStats
from bot.application.services.maker_kill_switch import (
    MakerKillSwitchConfig,
    MakerKillSwitchMonitor,
)


_T0 = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)


class _FakeClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


class _FakeHaltSwitch:
    """Minimal in-memory halt switch for tests."""

    def __init__(self) -> None:
        self._halted = False
        self._reason: str | None = None
        self.halt_calls: list[str] = []

    async def is_halted(self) -> bool:
        return self._halted

    async def halt(self, *, reason: str) -> None:
        self.halt_calls.append(reason)
        self._halted = True
        self._reason = reason

    async def resume(self) -> None:
        self._halted = False
        self._reason = None

    async def reason(self) -> str | None:
        return self._reason


class _FakeFillRepo:
    def __init__(self, stats: MakerExecutionStats) -> None:
        self.stats = stats
        self.calls: list[datetime] = []

    async def maker_stats_since(self, since: datetime) -> MakerExecutionStats:
        self.calls.append(since)
        return self.stats

    # Other Protocol methods unused in monitor tests.
    async def record_fill(self, fill: object) -> None: ...  # pragma: no cover
    async def fetch_fills_for_order(self, order_id: object) -> list: ...  # pragma: no cover
    async def total_filled_quantity(self, order_id: object) -> Decimal: ...  # pragma: no cover
    async def total_fees(self, order_id: object) -> Decimal: ...  # pragma: no cover
    async def maker_taker_breakdown(self, order_id: object) -> tuple[Decimal, Decimal]: ...  # pragma: no cover
    async def fills_in_window(self, *, start: datetime, end: datetime) -> list: ...  # pragma: no cover


def _build(stats: MakerExecutionStats, *, config: MakerKillSwitchConfig | None = None):
    halt = _FakeHaltSwitch()
    monitor = MakerKillSwitchMonitor(
        fills=_FakeFillRepo(stats),
        halt_switch=halt,
        clock=_FakeClock(_T0),
        config=config or MakerKillSwitchConfig(),
    )
    return monitor, halt


class TestEvaluateOnce:
    @pytest.mark.asyncio
    async def test_arms_when_capture_below_threshold_with_enough_fills(self) -> None:
        # 20% capture rate over 20 fills - below 0.30 threshold, sample >= 10.
        stats = MakerExecutionStats(
            fills_count=20,
            maker_qty=Decimal(2),
            taker_qty=Decimal(8),
            maker_fee_usd=Decimal("-0.01"),
            taker_fee_usd=Decimal("0.40"),
        )
        monitor, halt = _build(stats)

        decision = await monitor.evaluate_once()

        assert decision.armed is True
        assert decision.reason and "capture_rate" in decision.reason
        assert await halt.is_halted() is True
        assert len(halt.halt_calls) == 1
        assert "capture_rate" in halt.halt_calls[0]

    @pytest.mark.asyncio
    async def test_does_not_arm_when_capture_above_threshold(self) -> None:
        # 60% capture rate over 20 fills - comfortably above 0.30.
        stats = MakerExecutionStats(
            fills_count=20,
            maker_qty=Decimal(6),
            taker_qty=Decimal(4),
            maker_fee_usd=Decimal("-0.03"),
            taker_fee_usd=Decimal("0.20"),
        )
        monitor, halt = _build(stats)

        decision = await monitor.evaluate_once()

        assert decision.armed is False
        assert decision.reason is None
        assert await halt.is_halted() is False

    @pytest.mark.asyncio
    async def test_does_not_arm_when_sample_too_small(self) -> None:
        # 20% capture rate, but only 5 fills - below sample-adequacy gate (10).
        stats = MakerExecutionStats(
            fills_count=5,
            maker_qty=Decimal(1),
            taker_qty=Decimal(4),
            maker_fee_usd=Decimal(0),
            taker_fee_usd=Decimal("0.20"),
        )
        monitor, halt = _build(stats)

        decision = await monitor.evaluate_once()

        assert decision.armed is False
        assert decision.reason == "sample_too_small"
        assert await halt.is_halted() is False

    @pytest.mark.asyncio
    async def test_zero_fills_does_not_arm(self) -> None:
        stats = MakerExecutionStats(
            fills_count=0,
            maker_qty=Decimal(0),
            taker_qty=Decimal(0),
            maker_fee_usd=Decimal(0),
            taker_fee_usd=Decimal(0),
        )
        monitor, halt = _build(stats)

        decision = await monitor.evaluate_once()

        assert decision.armed is False
        assert decision.reason == "sample_too_small"
        assert await halt.is_halted() is False

    @pytest.mark.asyncio
    async def test_already_armed_is_no_op(self) -> None:
        # Switch already armed - even with a bad sample, no spurious arm.
        stats = MakerExecutionStats(
            fills_count=20,
            maker_qty=Decimal(2),
            taker_qty=Decimal(8),
            maker_fee_usd=Decimal(0),
            taker_fee_usd=Decimal("0.40"),
        )
        monitor, halt = _build(stats)
        await halt.halt(reason="prior")

        decision = await monitor.evaluate_once()

        assert decision.armed is False
        assert decision.reason == "already_armed"
        # Only the manual halt above; monitor must not have called halt again
        # on this cycle.
        assert len(halt.halt_calls) == 1

    @pytest.mark.asyncio
    async def test_queries_window_relative_to_clock(self) -> None:
        stats = MakerExecutionStats(
            fills_count=15,
            maker_qty=Decimal(7),
            taker_qty=Decimal(3),
            maker_fee_usd=Decimal(0),
            taker_fee_usd=Decimal("0.20"),
        )
        repo = _FakeFillRepo(stats)
        halt = _FakeHaltSwitch()
        config = MakerKillSwitchConfig(window_hours=6, min_capture_rate=Decimal("0.30"))
        monitor = MakerKillSwitchMonitor(
            fills=repo,
            halt_switch=halt,
            clock=_FakeClock(_T0),
            config=config,
        )

        await monitor.evaluate_once()

        assert repo.calls == [_T0 - timedelta(hours=6)]

    @pytest.mark.asyncio
    async def test_threshold_inclusive_lower_bound(self) -> None:
        # capture_rate == min_capture_rate must not arm (`<` strict).
        stats = MakerExecutionStats(
            fills_count=20,
            maker_qty=Decimal(3),
            taker_qty=Decimal(7),
            maker_fee_usd=Decimal(0),
            taker_fee_usd=Decimal("0.30"),
        )
        monitor, halt = _build(stats)

        decision = await monitor.evaluate_once()

        # 3/10 == 0.30 -> strictly not < threshold -> no arm
        assert decision.armed is False
        assert await halt.is_halted() is False


class TestConstructorValidation:
    def test_rejects_neither_fills_nor_uow_factory(self) -> None:
        with pytest.raises(ValueError, match="fills or uow_factory"):
            MakerKillSwitchMonitor(
                halt_switch=_FakeHaltSwitch(),
                clock=_FakeClock(_T0),
                config=MakerKillSwitchConfig(),
            )


class TestMakerExecutionStats:
    def test_capture_rate_zero_on_empty(self) -> None:
        stats = MakerExecutionStats(
            fills_count=0,
            maker_qty=Decimal(0),
            taker_qty=Decimal(0),
            maker_fee_usd=Decimal(0),
            taker_fee_usd=Decimal(0),
        )
        assert stats.capture_rate == Decimal(0)
        assert stats.total_qty == Decimal(0)

    def test_capture_rate_computed_correctly(self) -> None:
        stats = MakerExecutionStats(
            fills_count=10,
            maker_qty=Decimal("0.75"),
            taker_qty=Decimal("0.25"),
            maker_fee_usd=Decimal(0),
            taker_fee_usd=Decimal(0),
        )
        assert stats.capture_rate == Decimal("0.75")
        assert stats.total_qty == Decimal("1.00")
