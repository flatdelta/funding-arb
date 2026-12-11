"""Margin models - domain services for liquidation distance."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol


class MarginHealth(Protocol):
    """What the exit policy asks of a margin model, whichever one answers."""

    @property
    def min_ratio(self) -> Decimal: ...

    @property
    def exit_branch(self) -> str: ...


@dataclass(frozen=True, slots=True)
class LegMarginStatus:
    """Margin health of one position leg."""

    side: str  # "long" or "short"
    initial_margin: Decimal
    unrealized_loss: Decimal
    max_loss: Decimal  # initial_margin * (1 - maintenance_rate)
    margin_remaining: Decimal
    margin_ratio: Decimal  # 1.0 = full, 0.0 = liquidation
    liquidation_price: Decimal
    is_liquidated: bool


@dataclass(frozen=True, slots=True)
class PositionMarginStatus:
    """Combined margin status for both legs of a hedged position."""

    long_leg: LegMarginStatus
    short_leg: LegMarginStatus

    @property
    def is_any_liquidated(self) -> bool:
        return self.long_leg.is_liquidated or self.short_leg.is_liquidated

    @property
    def liquidated_side(self) -> str | None:
        """Returns 'long', 'short', or None."""
        if self.long_leg.is_liquidated:
            return "long"
        if self.short_leg.is_liquidated:
            return "short"
        return None

    @property
    def min_ratio(self) -> Decimal:
        """The lower of the two leg ratios - overall health indicator."""
        return min(self.long_leg.margin_ratio, self.short_leg.margin_ratio)

    @property
    def exit_branch(self) -> str:
        return "margin_pre_liq"


class LiquidationPolicy:
    """Pure domain service: computes per-leg margin status."""

    def __init__(
        self,
        *,
        leverage: Decimal,
        maintenance_rate: Decimal = Decimal("0.005"),
    ) -> None:
        if leverage <= 0:
            raise ValueError(f"leverage must be positive, got {leverage}")
        self._leverage = leverage
        self._maintenance_rate = maintenance_rate

    @property
    def leverage(self) -> Decimal:
        return self._leverage

    @property
    def maintenance_rate(self) -> Decimal:  # pragma: no cover - public getter, not used by current callers
        return self._maintenance_rate

    def compute_leg(
        self,
        *,
        entry_price: Decimal,
        current_price: Decimal,
        qty_abs: Decimal,
        is_long: bool,
        leverage: Decimal | None = None,
    ) -> LegMarginStatus:
        """Compute margin status for a single leg."""
        lev = self._leverage if leverage is None else leverage
        if lev <= 0:
            raise ValueError(f"leverage must be positive, got {lev}")
        margin = entry_price * qty_abs / lev
        max_loss = margin * (1 - self._maintenance_rate)

        if is_long:
            loss = max(Decimal(0), (entry_price - current_price) * qty_abs)
            liq_price = entry_price - max_loss / qty_abs
        else:
            loss = max(Decimal(0), (current_price - entry_price) * qty_abs)
            liq_price = entry_price + max_loss / qty_abs

        remaining = margin - loss
        ratio = remaining / margin if margin > 0 else Decimal(0)

        return LegMarginStatus(
            side="long" if is_long else "short",
            initial_margin=margin,
            unrealized_loss=loss,
            max_loss=max_loss,
            margin_remaining=remaining,
            margin_ratio=ratio,
            liquidation_price=max(Decimal(0), liq_price),
            is_liquidated=loss > max_loss,
        )

    def evaluate(
        self,
        *,
        long_entry: Decimal,
        short_entry: Decimal,
        long_price_now: Decimal,
        short_price_now: Decimal,
        qty_abs: Decimal,
        long_leverage: Decimal | None = None,
        short_leverage: Decimal | None = None,
    ) -> PositionMarginStatus:
        """Evaluate both legs of a hedged position."""
        return PositionMarginStatus(
            long_leg=self.compute_leg(
                entry_price=long_entry,
                current_price=long_price_now,
                qty_abs=qty_abs,
                is_long=True,
                leverage=long_leverage,
            ),
            short_leg=self.compute_leg(
                entry_price=short_entry,
                current_price=short_price_now,
                qty_abs=qty_abs,
                is_long=False,
                leverage=short_leverage,
            ),
        )


# Cross model


@dataclass(frozen=True, slots=True)
class VenueMarginStatus:
    """Cross-margin health of one venue account holding our legs."""

    exchange: str
    equity: Decimal  # venue equity, unrealised PnL included
    notional: Decimal  # sum of |qty| * mark over our open legs on the venue
    maintenance: Decimal  # venue-reported, else maintenance_rate * notional
    maintenance_source: str  # "venue" | "rate"

    @property
    def cushion(self) -> Decimal:
        return self.equity - self.maintenance

    @property
    def margin_ratio(self) -> Decimal:
        """Adverse move, as a fraction of the venue's current notional in our legs, that the account
        can absorb before liquidation. 0 = liquidated (or past it). With nothing open there is
        nothing to liquidate: 1.
        """
        if self.notional <= 0:
            return Decimal(1)
        return max(Decimal(0), self.cushion / self.notional)

    @property
    def is_liquidated(self) -> bool:
        return self.notional > 0 and self.cushion <= 0


@dataclass(frozen=True, slots=True)
class CrossLegMarginStatus:
    """One leg seen through its venue's account."""

    side: str  # "long" or "short"
    exchange: str
    notional: Decimal  # |qty| * mark
    unrealized_pnl: Decimal  # signed, price only
    venue: VenueMarginStatus

    @property
    def is_losing(self) -> bool:
        return self.unrealized_pnl < 0

    @property
    def margin_ratio(self) -> Decimal:
        """The venue's ratio while this leg is eating the cushion, 1 otherwise."""
        return self.venue.margin_ratio if self.is_losing else Decimal(1)


@dataclass(frozen=True, slots=True)
class CrossMarginStatus:
    """Both legs of a hedged position under the cross model."""

    long_leg: CrossLegMarginStatus
    short_leg: CrossLegMarginStatus

    @property
    def min_ratio(self) -> Decimal:
        return min(self.long_leg.margin_ratio, self.short_leg.margin_ratio)

    @property
    def exit_branch(self) -> str:
        return "venue_margin_pre_liq"

    @property
    def endangered_venue(self) -> str | None:
        """The venue whose account the losing leg is draining, if any."""
        worst = min((self.long_leg, self.short_leg), key=lambda leg: leg.margin_ratio)
        return worst.exchange if worst.is_losing else None


class CrossMarginPolicy:
    """Pure domain service: venue-level liquidation distance."""

    def __init__(self, *, maintenance_rate: Decimal) -> None:
        if maintenance_rate < 0 or maintenance_rate >= 1:
            raise ValueError(f"maintenance_rate must be in [0, 1), got {maintenance_rate}")
        self._maintenance_rate = maintenance_rate

    @property
    def maintenance_rate(self) -> Decimal:
        return self._maintenance_rate

    def evaluate_venue(
        self,
        *,
        exchange: str,
        equity: Decimal,
        leg_notionals: Sequence[Decimal],
        venue_maintenance: Decimal | None = None,
    ) -> VenueMarginStatus:
        """Account-level status from the venue's equity and our legs there."""
        notional = sum(leg_notionals, Decimal(0))
        if venue_maintenance is not None:
            maintenance, source = venue_maintenance, "venue"
        else:
            maintenance, source = notional * self._maintenance_rate, "rate"
        return VenueMarginStatus(
            exchange=exchange,
            equity=equity,
            notional=notional,
            maintenance=maintenance,
            maintenance_source=source,
        )

    def evaluate(
        self,
        *,
        long_exchange: str,
        short_exchange: str,
        long_entry: Decimal,
        short_entry: Decimal,
        long_price_now: Decimal,
        short_price_now: Decimal,
        qty_abs: Decimal,
        venues: Mapping[str, VenueMarginStatus],
    ) -> CrossMarginStatus | None:
        """Both legs against their venues; None when a venue is unread."""
        long_venue = venues.get(long_exchange)
        short_venue = venues.get(short_exchange)
        if long_venue is None or short_venue is None:
            return None
        return CrossMarginStatus(
            long_leg=CrossLegMarginStatus(
                side="long",
                exchange=long_exchange,
                notional=qty_abs * long_price_now,
                unrealized_pnl=(long_price_now - long_entry) * qty_abs,
                venue=long_venue,
            ),
            short_leg=CrossLegMarginStatus(
                side="short",
                exchange=short_exchange,
                notional=qty_abs * short_price_now,
                unrealized_pnl=(short_entry - short_price_now) * qty_abs,
                venue=short_venue,
            ),
        )
