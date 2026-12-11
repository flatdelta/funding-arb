from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, Protocol

from structlog import get_logger

from bot.application.ports.clock import Clock
from bot.application.ports.halt_switch import HaltSwitch
from bot.application.ports.order_fill_repository import (
    MakerExecutionStats,
    OrderFillRepository,
)


logger = get_logger()


# UoW-style context manager that yields an object with `order_fills`. Typed as
# Callable to match `uow_factory()` style in use across the bot without leaking
# the concrete UnitOfWork class into the application layer.
_UowFactory = Callable[[], "_UowCtx"]


class _UowCtx(Protocol):  # pragma: no cover - structural Protocol, satisfied by real UoW
    order_fills: OrderFillRepository

    async def __aenter__(self) -> _UowCtx: ...
    async def __aexit__(self, *args: Any) -> None: ...
    async def commit(self) -> None: ...


@dataclass(frozen=True, slots=True)
class MakerKillSwitchConfig:
    """Thresholds and window for the monitor's decision logic."""

    window_hours: int = 24
    min_capture_rate: Decimal = Decimal("0.30")
    min_fills_for_decision: int = 10


@dataclass(frozen=True, slots=True)
class MakerKillSwitchDecision:
    """Outcome of one monitor cycle. `armed` reflects whether the cycle ARMED the switch on this call -
    does not represent post-cycle state (use `halt_switch.is_halted()` for that).
    """

    armed: bool
    reason: str | None
    stats: MakerExecutionStats


class MakerKillSwitchMonitor:
    def __init__(
        self,
        *,
        halt_switch: HaltSwitch,
        clock: Clock,
        config: MakerKillSwitchConfig,
        fills: OrderFillRepository | None = None,
        uow_factory: _UowFactory | None = None,
    ) -> None:
        if fills is None and uow_factory is None:
            raise ValueError("MakerKillSwitchMonitor requires either fills or uow_factory")
        self._fills = fills
        self._uow_factory = uow_factory
        self._halt = halt_switch
        self._clock = clock
        self._config = config

    async def evaluate_once(self) -> MakerKillSwitchDecision:
        """Single sampling cycle. Returns the decision; logs the outcome."""
        if await self._halt.is_halted():
            stats = await self._fetch_stats()
            return MakerKillSwitchDecision(
                armed=False,
                reason="already_armed",
                stats=stats,
            )

        stats = await self._fetch_stats()
        decision = self._evaluate(stats)
        if decision.armed:
            await self._halt.halt(reason=decision.reason or "phase_x_threshold_breach")
            logger.warning(
                "maker_kill_switch_armed",
                reason=decision.reason,
                capture_rate=str(stats.capture_rate),
                fills_count=stats.fills_count,
                maker_qty=str(stats.maker_qty),
                taker_qty=str(stats.taker_qty),
                window_hours=self._config.window_hours,
            )
        else:
            logger.info(
                "maker_kill_switch_evaluated",
                armed=False,
                capture_rate=str(stats.capture_rate),
                fills_count=stats.fills_count,
                window_hours=self._config.window_hours,
            )
        return decision

    async def _fetch_stats(self) -> MakerExecutionStats:
        now = self._clock.now()
        since = now - timedelta(hours=self._config.window_hours)
        if self._fills is not None:
            return await self._fills.maker_stats_since(since)
        # Production path: open a short UoW per cycle. Pragma'd because this
        # branch is exercised only via the live DI wiring path; the injectable
        # `fills` form is what the unit tests use.
        async with self._uow_factory() as uow:  # type: ignore[misc]  # pragma: no cover - DI-only path
            return await uow.order_fills.maker_stats_since(since)

    def _evaluate(self, stats: MakerExecutionStats) -> MakerKillSwitchDecision:
        # Sample-adequacy gate: refuse to arm on too-small samples. Returns
        # "would arm if sample sufficient" reason only if the capture rate is
        # actually below threshold - small but healthy samples log clean.
        if stats.fills_count < self._config.min_fills_for_decision:
            return MakerKillSwitchDecision(
                armed=False,
                reason="sample_too_small",
                stats=stats,
            )

        if stats.capture_rate < self._config.min_capture_rate:
            return MakerKillSwitchDecision(
                armed=True,
                reason=(
                    f"capture_rate {stats.capture_rate:.3f} < "
                    f"{self._config.min_capture_rate} over "
                    f"{self._config.window_hours}h "
                    f"(n={stats.fills_count})"
                ),
                stats=stats,
            )

        return MakerKillSwitchDecision(
            armed=False,
            reason=None,
            stats=stats,
        )
