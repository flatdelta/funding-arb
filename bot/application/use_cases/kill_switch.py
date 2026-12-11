"""Single "can I trade right now?" authority. Combines."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from structlog import get_logger

from bot.application.ports.halt_switch import HaltSwitch
from bot.application.use_cases.daily_pnl import DailyPnLTracker
from bot.application.use_cases.margin_monitor import MarginCheck, MarginMonitorUseCase
from bot.domain.value_objects.symbol import Exchange


logger = get_logger()


@dataclass(frozen=True, slots=True)
class KillSwitchDecision:
    """Verdict from KillSwitchUseCase.check / check_all."""

    allowed: bool
    reasons: list[str] = field(default_factory=list)
    # Populated when check_all was used or when margin was inspected
    margin: MarginCheck | None = None

    @property
    def first_reason(self) -> str | None:
        return self.reasons[0] if self.reasons else None


class KillSwitchUseCase:
    def __init__(
        self,
        *,
        halt_switch: HaltSwitch,
        daily_pnl: DailyPnLTracker,
        margin_monitor: MarginMonitorUseCase,
        daily_loss_limit_usd: Decimal,
    ) -> None:
        self._halt = halt_switch
        self._pnl = daily_pnl
        self._margin = margin_monitor
        # Store as a positive threshold; losses are negative realized_pnl.
        self._daily_loss_limit = abs(daily_loss_limit_usd)

    async def check(self, *, exchanges: list[Exchange]) -> KillSwitchDecision:
        """Short-circuit evaluation for the pre-trade guard path. Returns as soon as one blocker is
        found; avoids network calls when a cheaper check already blocks.
        """
        # 1. Halt
        if await self._halt.is_halted():
            reason = await self._halt.reason()
            return KillSwitchDecision(
                allowed=False,
                reasons=[f"halted by operator: {reason or 'no reason given'}"],
            )

        # 2. Daily loss
        pnl = await self._pnl.pnl_today()
        if pnl.amount < -self._daily_loss_limit:
            return KillSwitchDecision(
                allowed=False,
                reasons=[f"daily loss {pnl.amount:.2f} exceeds limit -{self._daily_loss_limit:.2f}"],
            )

        # 3. Margin - call only gateways we care about via for_exchanges.
        full_check = await self._margin.check()
        relevant = full_check.for_exchanges(exchanges)
        if not relevant.all_safe:
            return KillSwitchDecision(
                allowed=False,
                reasons=relevant.blocking_reasons,
                margin=relevant,
            )

        return KillSwitchDecision(allowed=True, reasons=[], margin=relevant)

    async def check_all(self, *, exchanges: list[Exchange]) -> KillSwitchDecision:
        """Evaluate every check regardless of early blockers. Used by the /killstatus command so the
        operator sees the full picture (not just the first blocker).
        """
        reasons: list[str] = []

        if await self._halt.is_halted():
            r = await self._halt.reason()
            reasons.append(f"halted by operator: {r or 'no reason given'}")

        pnl = await self._pnl.pnl_today()
        if pnl.amount < -self._daily_loss_limit:
            reasons.append(f"daily loss {pnl.amount:.2f} exceeds limit -{self._daily_loss_limit:.2f}")

        margin = await self._margin.check()
        relevant = margin.for_exchanges(exchanges) if exchanges else margin
        if not relevant.all_safe:
            reasons.extend(relevant.blocking_reasons)

        return KillSwitchDecision(
            allowed=not reasons,
            reasons=reasons,
            margin=relevant,
        )
