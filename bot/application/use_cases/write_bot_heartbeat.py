"""WriteBotHeartbeatUseCase - sample bot liveness + persist via BotHeartbeatWriter."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from structlog import get_logger

from bot.application.ports.bot_heartbeat_writer import BotHeartbeatWriter
from bot.application.ports.halt_switch import HaltSwitch
from shared.json_contracts import BotHeartbeatSnapshot


logger = get_logger()


def _utcnow() -> datetime:
    return datetime.now(UTC)


class WriteBotHeartbeatUseCase:
    def __init__(
        self,
        *,
        writer: BotHeartbeatWriter,
        halt_switch: HaltSwitch,
        version: str | None = None,
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._writer = writer
        self._halt = halt_switch
        self._version = version
        self._now = now
        self._phase = "starting"
        self._detail: str | None = None
        self._loop_tick = 0
        self._started_at = now()
        self._phase_timeouts = 0
        self._last_phase_timeout_ts: str | None = None
        self._last_phase_timeout_phase: str | None = None

    # lifecycle transitions (called by the composition root)

    def mark_running(self) -> None:
        self._phase = "running"
        self._detail = None

    def mark_stopped(self, detail: str | None = None) -> None:
        self._phase = "stopped"
        self._detail = detail

    def mark_error(self, detail: str) -> None:
        self._phase = "error"
        self._detail = detail

    def record_phase_timeout(self, phase: str) -> None:
        """Count a tick-phase watchdog trip (scan/open/... blew its budget)."""
        self._phase_timeouts += 1
        self._last_phase_timeout_ts = self._now().isoformat()
        self._last_phase_timeout_phase = phase

    # periodic write

    async def execute(self) -> None:
        now = self._now()
        self._loop_tick += 1

        state = self._phase
        detail = self._detail
        # Only a *running* bot can be "halted" - a stopped/error/starting phase
        # is terminal or pre-trading and must not be masked by the halt file.
        # Keeps status single-sourced (req 5 of the spec).
        if state == "running" and await self._halt.is_halted():
            state = "halted"
            detail = await self._halt.reason()

        uptime = int((now - self._started_at).total_seconds())
        snapshot = BotHeartbeatSnapshot(
            ts=now.isoformat(),
            state=state,
            detail=detail,
            loop_tick=self._loop_tick,
            uptime_seconds=max(0, uptime),
            version=self._version,
            phase_timeouts=self._phase_timeouts,
            last_phase_timeout_ts=self._last_phase_timeout_ts,
            last_phase_timeout_phase=self._last_phase_timeout_phase,
        )
        try:
            await self._writer.write(snapshot)
        except Exception as exc:
            # Side-channel for observability - never fail the bot's main path
            # because of a dashboard write hiccup.
            logger.warning("bot_heartbeat_write_failed", error=str(exc))
