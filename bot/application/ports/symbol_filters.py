"""SymbolFiltersProvider - per-(exchange, symbol) filters lookup."""

from __future__ import annotations

from typing import Protocol

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.domain.value_objects.symbol_filters import SymbolFilters


class SymbolFiltersProvider(Protocol):
    """Read/write interface for a symbol-filter registry."""

    def get(self, exchange: Exchange, symbol: Symbol) -> SymbolFilters | None:
        """Lookup filters. Returns None if not loaded for this pair."""
        ...

    def register(
        self,
        exchange: Exchange,
        symbol: Symbol,
        filters: SymbolFilters,
    ) -> None:
        """Store filters for later lookup. Overwrites any prior entry."""
        ...

    def unregister_exchange(self, exchange: Exchange) -> int:
        """Drop all registrations for `exchange`. Returns count removed."""
        ...

    def loaded_symbols(self, exchange: Exchange) -> list[Symbol]:
        """All symbols registered for `exchange`. Useful for diagnostics ("why was BULLAUSDT rejected -
        is it in the registry?").
        """
        ...
