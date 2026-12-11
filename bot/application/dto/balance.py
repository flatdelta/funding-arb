"""Balance DTO - account balance snapshot from an exchange."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange


@dataclass(frozen=True, slots=True)
class Balance:
    """Point-in-time snapshot of account equity and margin usage."""

    exchange: Exchange
    # Total equity: wallet balance + unrealized PnL. Liquidation reference.
    total_equity: Money
    # Margin currently locked by open positions.
    used_margin: Money
    # Margin available to open new positions (total_equity - used_margin, minus
    # any exchange-specific reserves).
    free_margin: Money
    timestamp: datetime
    # Maintenance margin the venue itself requires for everything the account
    # holds - the liquidation line, in the venue's own arithmetic (tiers
    # included). None when the venue does not report it; the cross margin model
    # then falls back to a configured rate.
    maintenance_margin: Money | None = None

    @property
    def margin_ratio(self) -> Decimal:
        """used_margin / total_equity; 0 = empty, 1 = fully utilised."""
        if self.total_equity.amount == 0:
            return Decimal(0)
        return self.used_margin.amount / self.total_equity.amount

    @property
    def free_ratio(self) -> Decimal:
        """free_margin / total_equity. Complement of margin_ratio."""
        if self.total_equity.amount == 0:
            return Decimal(0)
        return self.free_margin.amount / self.total_equity.amount
