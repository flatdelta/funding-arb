"""Abstracts "how funding gets into gateway state" so that AccrueFundingUseCase sees a uniform picture."""

from __future__ import annotations

from typing import Protocol


class FundingSimulator(Protocol):
    async def tick(self) -> None:
        """Refresh simulated funding for all open positions. No-op in live mode."""
        ...
