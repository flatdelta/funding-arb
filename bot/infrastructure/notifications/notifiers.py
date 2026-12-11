"""NullNotifier - discards messages (tests, backtests). LogNotifier - writes to structlog (fallback)."""

from __future__ import annotations

import logging
from typing import Any

import structlog

from bot.application.ports.notifier import Severity


logger = structlog.get_logger()


class NullNotifier:
    async def send(self, *, severity: Severity, message: str) -> None:
        pass


class LogNotifier:
    _LEVEL_MAP = {
        Severity.INFO: logging.INFO,
        Severity.WARNING: logging.WARNING,
        Severity.ERROR: logging.ERROR,
    }

    async def send(self, *, severity: Severity, message: str) -> None:
        level = self._LEVEL_MAP.get(severity, logging.INFO)
        logger.log(level, "notify", severity=severity.value, message=message)


class TelegramNotifier:  # pragma: no cover - aiohttp-driven; tested manually against Telegram bot in dry-run
    """Send notifications via Telegram Bot API."""

    _EMOJI = {
        Severity.INFO: "\U0001f4cb",  # clipboard
        Severity.WARNING: "\u26a0\ufe0f",  # warning sign
        Severity.ERROR: "\U0001f534",  # red circle
    }

    def __init__(self, *, bot_token: str, chat_id: str) -> None:
        self._url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        self._chat_id = chat_id
        self._log = LogNotifier()
        self._session: Any = None

    async def _get_session(self) -> Any:
        if self._session is None or self._session.closed:
            import aiohttp

            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10),
            )
        return self._session

    async def send(self, *, severity: Severity, message: str) -> None:
        await self._log.send(severity=severity, message=message)

        emoji = self._EMOJI.get(severity, "")
        text = f"{emoji} {message}"

        try:
            session = await self._get_session()
            await session.post(
                self._url,
                json={
                    "chat_id": self._chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
            )
        except Exception:
            logger.warning("telegram_send_failed", chat_id=self._chat_id)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
