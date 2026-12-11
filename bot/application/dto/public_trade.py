"""PublicTrade - one observed trade from an exchange's public trade feed."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from bot.domain.value_objects.symbol import Exchange, Symbol


@dataclass(frozen=True, slots=True)
class PublicTrade:
    symbol: Symbol
    exchange: Exchange
    price: Decimal
    timestamp: datetime

    def __post_init__(self) -> None:
        if self.price <= 0:  # pragma: no cover - DTO invariant guard
            raise ValueError(f"PublicTrade.price must be positive (got {self.price})")
        if self.timestamp.tzinfo is None:  # pragma: no cover - DTO invariant guard
            raise ValueError("PublicTrade.timestamp must be timezone-aware")
