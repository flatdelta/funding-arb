"""WriteGateStateUseCase - sample current gates + persist via GateStateWriter."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from structlog import get_logger

from bot.application.dto.gate_state import (
    GateStateSnapshot,
    HaltSwitchSnapshot,
    KillSwitchSnapshot,
    PreLiqSnapshot,
)
from bot.application.ports.gate_state_writer import GateStateWriter
from bot.application.ports.halt_switch import HaltSwitch
from bot.application.use_cases.kill_switch import KillSwitchUseCase
from bot.application.use_cases.margin_monitor import MarginMonitorUseCase
from bot.domain.value_objects.symbol import Exchange


logger = get_logger()


class WriteGateStateUseCase:
    def __init__(
        self,
        *,
        writer: GateStateWriter,
        halt_switch: HaltSwitch,
        kill_switch: KillSwitchUseCase,
        margin_monitor: MarginMonitorUseCase,
        max_margin_ratio: float,
        exchanges: Sequence[Exchange],
    ) -> None:
        self._writer = writer
        self._halt = halt_switch
        self._kill = kill_switch
        self._margin = margin_monitor
        self._max_margin_ratio = max_margin_ratio
        self._exchanges = list(exchanges)
        self._kill_since: datetime | None = None
        self._halt_since: datetime | None = None
        self._since_seeded = False

    async def execute(self) -> None:
        now = datetime.now(UTC)
        await self._seed_since_once()

        # halt
        halted = await self._halt.is_halted()
        halt_reason = await self._halt.reason() if halted else None
        self._halt_since = self._transition(self._halt_since, active=halted, now=now)
        halt_block = HaltSwitchSnapshot(
            halted=halted,
            since=self._halt_since,
            reason=halt_reason,
        )

        # kill (composite - halt + daily PnL + margin)
        kill_decision = await self._kill.check_all(exchanges=self._exchanges)
        kill_active = not kill_decision.allowed
        self._kill_since = self._transition(self._kill_since, active=kill_active, now=now)
        kill_block = KillSwitchSnapshot(
            active=kill_active,
            since=self._kill_since,
            reason=kill_decision.first_reason,
            reasons=tuple(kill_decision.reasons),
        )

        # pre_liq (margin headroom)
        margin_check = kill_decision.margin
        if margin_check is None:  # pragma: no cover - defensive fallback; check_all currently always populates margin
            margin_check = await self._margin.check()

        ratios = [float(s.ratio) for s in margin_check.per_exchange]
        current_max = max(ratios) if ratios else None
        unsafe = tuple(sorted(str(s.exchange) for s in margin_check.per_exchange if not s.safe))
        pre_liq_block = PreLiqSnapshot(
            threshold=self._max_margin_ratio,
            last_check_at=now,
            current_max_margin_ratio=current_max,
            unsafe_exchanges=unsafe,
        )

        snapshot = GateStateSnapshot(
            kill_switch=kill_block,
            halt_switch=halt_block,
            pre_liq=pre_liq_block,
        )
        try:
            await self._writer.write(snapshot)
        except Exception as exc:
            # Side-channel for observability - never fail the bot's main path
            # because of a dashboard write hiccup.
            logger.warning("gate_state_write_failed", error=str(exc))

    @staticmethod
    def _transition(since: datetime | None, *, active: bool, now: datetime) -> datetime | None:
        """since = when the switch flipped to its CURRENT active state."""
        if not active:
            return None
        return since if since is not None else now

    async def _seed_since_once(self) -> None:
        """Carry ``since`` across restarts from the last on-disk snapshot."""
        if self._since_seeded:
            return
        self._since_seeded = True
        try:
            previous = await self._writer.read_previous()
        except Exception:  # pragma: no cover - best-effort seed; a broken file is just "no previous"
            return
        if previous is None:
            return
        if previous.kill_switch is not None and previous.kill_switch.active:
            self._kill_since = previous.kill_switch.since
        if previous.halt_switch is not None and previous.halt_switch.halted:
            self._halt_since = previous.halt_switch.since
