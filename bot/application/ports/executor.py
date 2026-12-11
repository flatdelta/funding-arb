from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol

from bot.application.services.maker_execution_policy import (
    FillEvent,
    LegSpec,
    MakerConfig,
)


@dataclass(frozen=True, slots=True)
class LegExecutionResult:
    """Final outcome of executing one leg."""

    leg: LegSpec
    fills: tuple[FillEvent, ...]
    outcome: Literal["filled", "partially_filled", "failed"]
    fallback_count: int
    total_filled_qty: Decimal
    total_fees_usd: Decimal
    exchange_order_id: str | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        if self.total_filled_qty < 0:
            raise ValueError(f"total_filled_qty must be non-negative (got {self.total_filled_qty})")
        if self.fallback_count < 0:
            raise ValueError(f"fallback_count must be non-negative (got {self.fallback_count})")
        if self.outcome == "failed" and self.error is None:
            raise ValueError("LegExecutionResult.outcome='failed' requires error message")


class ExecutorPort(Protocol):
    """The contract Use cases (M8) depend on for routine entries/exits."""

    async def execute_leg(
        self,
        spec: LegSpec,
        config: MakerConfig,
    ) -> LegExecutionResult:
        """Execute one leg under maker-first semantics."""
        ...

    async def execute_paired(
        self,
        long_spec: LegSpec,
        short_spec: LegSpec,
        config: MakerConfig,
    ) -> tuple[LegExecutionResult, LegExecutionResult]:
        """Execute both legs of a paired entry/exit with hedge-sync."""
        ...
