"""An external kill-switch - the bot checks it before opening new positions. Designed so that an
operator can halt trading without restarting the bot.
"""

from __future__ import annotations

from typing import Protocol


class HaltSwitch(Protocol):
    async def is_halted(self) -> bool:
        """True if trading should be halted."""
        ...

    async def halt(self, *, reason: str) -> None:
        """Activate the halt. `reason` is preserved where the impl supports it."""
        ...

    async def resume(self) -> None: ...

    async def reason(self) -> str | None:
        """If halted, a human-readable reason; otherwise None."""
        ...
