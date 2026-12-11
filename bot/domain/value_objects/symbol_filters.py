"""SymbolFilters - per-symbol trading constraints from the exchange."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class SymbolFilters:
    """Trading constraints for a single (exchange, symbol) pair."""

    min_qty: Decimal = Decimal(0)
    step_size: Decimal = Decimal(0)
    # MARKET_LOT_SIZE.maxQty on Aster/Binance is stricter than LOT_SIZE.maxQty
    # and applies to MARKET orders specifically.
    max_qty: Decimal = Decimal(0)
    min_notional: Decimal = Decimal(0)
    price_tick: Decimal = Decimal(0)
    # Default True so that legacy code-paths (and the no-op
    # NullSymbolFiltersProvider) don't accidentally start blocking entries.
    # Loaders populate this from /fapi/v3/exchangeInfo.symbols[].status (Aster,
    # Binance) and /api/v5/public/instruments.state (OKX), normalised to a bool.
    tradable: bool = True

    def floor_quantity(self, raw: Decimal) -> Decimal:
        """Round `raw` DOWN to the nearest multiple of step_size."""
        if self.step_size <= 0:
            return raw
        return (raw // self.step_size) * self.step_size

    def cap_quantity(self, raw: Decimal) -> Decimal:
        """Clamp `raw` DOWN to max_qty (the MARKET-order cap)."""
        if self.max_qty <= 0:
            return raw
        return min(raw, self.max_qty)

    def round_price_down(self, raw: Decimal) -> Decimal:
        """Round `raw` DOWN to the nearest multiple of price_tick."""
        if self.price_tick <= 0:
            return raw
        return (raw // self.price_tick) * self.price_tick

    def round_price_up(self, raw: Decimal) -> Decimal:
        """Round `raw` up to the nearest multiple of price_tick."""
        if self.price_tick <= 0:
            return raw
        quotient = raw // self.price_tick
        if raw % self.price_tick == 0:
            return quotient * self.price_tick
        return (quotient + 1) * self.price_tick

    def quantity_passes(self, qty: Decimal) -> bool:
        """True if `qty` is >= min_qty. Pair with floor_quantity."""
        return qty >= self.min_qty

    def notional_passes(self, qty: Decimal, price: Decimal) -> bool:
        """True if price * qty >= min_notional. 0 means no constraint."""
        if self.min_notional <= 0:
            return True
        return price * qty >= self.min_notional


def combine_restrictive(a: SymbolFilters, b: SymbolFilters) -> SymbolFilters:
    """Merge two filter sets by taking the MORE RESTRICTIVE value for each."""

    def _max_or_either(x: Decimal, y: Decimal) -> Decimal:
        # Zero means "no constraint reported"; the other side wins.
        if x <= 0:
            return y
        if y <= 0:
            return x
        return max(x, y)

    def _min_or_either(x: Decimal, y: Decimal) -> Decimal:
        # For an UPPER bound the more restrictive value is the SMALLER one.
        # Zero means "no cap reported"; the other side wins.
        if x <= 0:
            return y
        if y <= 0:
            return x
        return min(x, y)

    return SymbolFilters(
        min_qty=_max_or_either(a.min_qty, b.min_qty),
        step_size=_max_or_either(a.step_size, b.step_size),
        max_qty=_min_or_either(a.max_qty, b.max_qty),
        min_notional=_max_or_either(a.min_notional, b.min_notional),
        price_tick=_max_or_either(a.price_tick, b.price_tick),
        tradable=a.tradable and b.tradable,
    )
