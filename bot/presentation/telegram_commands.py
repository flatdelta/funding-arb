"""Telegram command handler - polls getUpdates in a background task."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import structlog


if TYPE_CHECKING:
    from bot.application.ports.halt_switch import HaltSwitch
    from bot.application.use_cases.kill_switch import KillSwitchUseCase
    from bot.domain.value_objects.symbol import Exchange
    from bot.presentation.bot import TradingBot


logger = structlog.get_logger("bot.telegram")


class TelegramCommandHandler:
    """Polls Telegram getUpdates and dispatches commands to TradingBot."""

    def __init__(
        self,
        *,
        bot_token: str,
        chat_id: str,
        trading_bot: TradingBot,
        halt_switch: HaltSwitch | None = None,
        kill_switch: KillSwitchUseCase | None = None,
        kill_switch_exchanges: list[Exchange] | None = None,
    ) -> None:
        self._token = bot_token
        self._chat_id = str(chat_id)
        self._bot = trading_bot
        self._halt = halt_switch
        self._kill_switch = kill_switch
        self._kill_exchanges = kill_switch_exchanges or []
        self._base_url = f"https://api.telegram.org/bot{bot_token}"
        self._offset = 0
        self._running = True

    async def run(self) -> None:
        """Long-poll Telegram for updates. Cancel the task to stop."""
        logger.info("telegram_commands_started")
        import aiohttp

        async with aiohttp.ClientSession() as session:
            while self._running:
                try:
                    updates = await self._poll(session)
                    for update in updates:
                        await self._handle_update(session, update)
                except asyncio.CancelledError:
                    break
                except Exception:
                    logger.debug("telegram_poll_error", exc_info=True)
                    await asyncio.sleep(5)

    async def stop(self) -> None:
        self._running = False

    async def _poll(self, session: Any) -> list[dict]:
        """Long-poll getUpdates with 30s timeout."""
        url = f"{self._base_url}/getUpdates"
        params = {"offset": self._offset, "timeout": 30, "allowed_updates": '["message"]'}

        async with session.get(url, params=params, timeout=40) as resp:
            data = await resp.json()

        if not data.get("ok"):
            return []

        updates: list[dict[str, Any]] = data.get("result", [])
        if updates:
            self._offset = updates[-1]["update_id"] + 1
        return updates

    async def _handle_update(self, session: Any, update: dict) -> None:
        """Dispatch a single update to the appropriate handler."""
        msg = update.get("message", {})
        text = msg.get("text", "").strip()
        chat_id = str(msg.get("chat", {}).get("id", ""))

        # Only respond to our configured chat
        if chat_id != self._chat_id:
            return

        if not text.startswith("/"):
            return

        command = text.split()[0].split("@")[0].lower()  # strip @botname

        handlers = {
            "/status": self._bot.handle_status,
            "/positions": self._bot.handle_positions,
            "/pos": self._bot.handle_positions,
            "/scan": self._bot.handle_scan,
            "/pause": self._bot.handle_pause,
            "/halt": self._handle_halt,
            "/resume": self._handle_resume,
            "/killstatus": self._handle_killstatus,
            "/help": self._handle_help,
        }

        handler = handlers.get(command)
        if handler is None:
            response = f"Unknown command: {command}\nUse /help for available commands."
        else:
            try:
                response = await handler()
            except Exception as exc:
                logger.warning("command_failed", command=command, error=repr(exc))
                response = f"Command failed: {exc}"

        await self._send(session, response)

    async def _handle_help(self) -> str:
        return (
            "Available commands:\n"
            "/status - uptime, holding, mode\n"
            "/positions - open position details\n"
            "/scan - top 5 candidates now\n"
            "/pause - stop the bot\n"
            "/halt <reason> - activate kill switch\n"
            "/resume - deactivate kill switch\n"
            "/killstatus - show all active blockers\n"
            "/help - this message"
        )

    async def _handle_halt(self) -> str:
        if self._halt is None:
            return "halt switch not configured"
        if await self._halt.is_halted():
            existing = await self._halt.reason()
            return f"already halted: {existing or 'no reason'}"
        # Without command-arg parsing we record a generic reason; operators who
        # want a custom reason can SSH-touch the halt file directly.
        await self._halt.halt(reason="halted via /halt telegram command")
        return "halted. no new positions will be opened. /resume to continue."

    async def _handle_resume(self) -> str:
        if self._halt is None:
            return "halt switch not configured"
        if not await self._halt.is_halted():
            return "not halted; nothing to resume"
        await self._halt.resume()
        return "resumed. kill switch cleared."

    async def _handle_killstatus(self) -> str:
        if self._kill_switch is None:
            return "kill switch not configured"
        verdict = await self._kill_switch.check_all(exchanges=self._kill_exchanges)
        if verdict.allowed:
            return "✓ trading allowed (no active blockers)"
        lines = ["✗ trading BLOCKED:"]
        lines.extend(f"  · {r}" for r in verdict.reasons)
        return "\n".join(lines)

    async def _send(self, session: Any, text: str) -> None:
        """Send a message to the configured chat."""
        url = f"{self._base_url}/sendMessage"
        try:
            await session.post(
                url,
                json={
                    "chat_id": self._chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
                timeout=10,
            )
        except Exception:
            logger.debug("telegram_send_failed", exc_info=True)
