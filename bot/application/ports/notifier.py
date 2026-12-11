"""Outbound alerts (Telegram, email, webhooks). Kept minimal; richer templating belongs in the
infrastructure implementation.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class Notifier(Protocol):
    async def send(self, *, severity: Severity, message: str) -> None: ...
