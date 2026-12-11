"""Notifier adapters: Telegram through the bot's client, or the log."""

from __future__ import annotations

import structlog

from guardian.infrastructure.bot_adapters import Severity, TelegramNotifier


_log = structlog.get_logger("guardian.notify")

_SEVERITY = {"info": Severity.INFO, "warning": Severity.WARNING, "error": Severity.ERROR}


class LogNotifier:
    async def send(self, *, severity: str, message: str) -> None:
        _log.log(
            {"info": 20, "warning": 30, "error": 40}.get(severity, 20),
            "guardian_notify",
            severity=severity,
            message=message,
        )


class TelegramNotifierAdapter:
    """Map the guardian's string severities onto the bot's Telegram client."""

    def __init__(self, inner: TelegramNotifier) -> None:
        self._inner = inner

    async def send(self, *, severity: str, message: str) -> None:
        await self._inner.send(severity=_SEVERITY.get(severity, Severity.WARNING), message=message)

    async def close(self) -> None:
        await self._inner.close()


def build_notifier(*, bot_token: str, chat_id: str) -> LogNotifier | TelegramNotifierAdapter:
    if bot_token and chat_id:
        return TelegramNotifierAdapter(TelegramNotifier(bot_token=bot_token, chat_id=chat_id))
    return LogNotifier()
