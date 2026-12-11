"""MarginMonitor - application service for margin health monitoring."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.domain.entities.position import Position
from bot.domain.entities.position_types import PositionId
from bot.domain.services.liquidation_policy import LiquidationPolicy
from bot.domain.value_objects.money import Price


@dataclass(frozen=True, slots=True)
class MarginAlert:
    """Alert for a position leg approaching liquidation."""

    symbol: str
    exchange: str
    leg_side: str
    margin_ratio: Decimal
    unrealized_loss: Decimal
    initial_margin: Decimal
    entry_price: Decimal
    current_price: Decimal
    liquidation_price: Decimal


@dataclass(frozen=True, slots=True)
class LiquidationEvent:
    """A position that should be force-closed due to per-leg liquidation."""

    position_id: PositionId
    symbol: str
    liquidated_leg: str
    margin_lost: Decimal
    surviving_leg_pnl: Decimal
    funding: Decimal


class MarginMonitor:
    """Application service: checks margin health using LiquidationPolicy."""

    def __init__(
        self,
        *,
        leverage: Decimal,
        maintenance_rate: Decimal = Decimal("0.005"),
        alert_threshold: Decimal = Decimal("0.5"),
    ) -> None:
        self._policy = LiquidationPolicy(leverage=leverage, maintenance_rate=maintenance_rate)
        self._alert_threshold = alert_threshold

    def check_position(
        self,
        pos: Position,
        long_price_now: Price,
        short_price_now: Price,
    ) -> list[MarginAlert]:
        """Check both legs. Returns alerts for any leg below alert_threshold."""
        if pos.long_leg is None or pos.short_leg is None:  # pragma: no cover - guard for half-open positions
            return []

        status = self._policy.evaluate(
            long_entry=pos.long_leg.price.value,
            short_entry=pos.short_leg.price.value,
            long_price_now=long_price_now.value,
            short_price_now=short_price_now.value,
            qty_abs=pos.long_leg.quantity.abs,
        )

        alerts: list[MarginAlert] = []
        if status.long_leg.margin_ratio < self._alert_threshold:
            alerts.append(
                MarginAlert(
                    symbol=str(pos.symbol),
                    exchange=str(pos.pair.long_exchange),
                    leg_side="long",
                    margin_ratio=status.long_leg.margin_ratio,
                    unrealized_loss=status.long_leg.unrealized_loss,
                    initial_margin=status.long_leg.initial_margin,
                    entry_price=pos.long_leg.price.value,
                    current_price=long_price_now.value,
                    liquidation_price=status.long_leg.liquidation_price,
                )
            )
        if status.short_leg.margin_ratio < self._alert_threshold:
            alerts.append(
                MarginAlert(
                    symbol=str(pos.symbol),
                    exchange=str(pos.pair.short_exchange),
                    leg_side="short",
                    margin_ratio=status.short_leg.margin_ratio,
                    unrealized_loss=status.short_leg.unrealized_loss,
                    initial_margin=status.short_leg.initial_margin,
                    entry_price=pos.short_leg.price.value,
                    current_price=short_price_now.value,
                    liquidation_price=status.short_leg.liquidation_price,
                )
            )
        return alerts

    def check_liquidation(
        self,
        pos: Position,
        long_price_now: Price,
        short_price_now: Price,
    ) -> LiquidationEvent | None:
        """Check if either leg is past liquidation. Returns event or None."""
        if pos.long_leg is None or pos.short_leg is None:  # pragma: no cover - guard for half-open positions
            return None

        status = self._policy.evaluate(
            long_entry=pos.long_leg.price.value,
            short_entry=pos.short_leg.price.value,
            long_price_now=long_price_now.value,
            short_price_now=short_price_now.value,
            qty_abs=pos.long_leg.quantity.abs,
        )

        if not status.is_any_liquidated:
            return None

        if status.long_leg.is_liquidated:
            surviving_pnl = (pos.short_leg.price.value - short_price_now.value) * pos.long_leg.quantity.abs
            return LiquidationEvent(
                position_id=pos.id,
                symbol=str(pos.symbol),
                liquidated_leg="long",
                margin_lost=status.long_leg.max_loss,
                surviving_leg_pnl=surviving_pnl,
                funding=pos.funding_received.amount,
            )

        surviving_pnl = (long_price_now.value - pos.long_leg.price.value) * pos.long_leg.quantity.abs
        return LiquidationEvent(
            position_id=pos.id,
            symbol=str(pos.symbol),
            liquidated_leg="short",
            margin_lost=status.short_leg.max_loss,
            surviving_leg_pnl=surviving_pnl,
            funding=pos.funding_received.amount,
        )
