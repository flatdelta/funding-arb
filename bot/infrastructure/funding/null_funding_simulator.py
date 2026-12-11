"""NullFundingSimulator - no-op for live trading mode."""

from __future__ import annotations


class NullFundingSimulator:
    """In live mode real exchanges report funding; nothing to simulate."""

    async def tick(self) -> None:
        return None
