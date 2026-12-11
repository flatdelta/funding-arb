"""NullSymbolFiltersProvider - no-op implementation for tests and for the brief window between use-case
construction and filters being loaded.
"""

from __future__ import annotations

from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.domain.value_objects.symbol_filters import SymbolFilters


class NullSymbolFiltersProvider(SymbolFiltersProvider):
    """No-op provider - returns permissive (all-zero) filters for any lookup."""

    # Module-level singleton filter value; safe to share because SymbolFilters
    # is frozen / immutable.
    _PERMISSIVE = SymbolFilters()

    def get(self, exchange: Exchange, symbol: Symbol) -> SymbolFilters | None:
        # Note: returns the permissive instance, not None. Returning None would
        # cause _apply_symbol_filters to Reject with EXCHANGE_UNAVAILABLE - the
        # opposite of what we want in tests.
        return self._PERMISSIVE

    def register(
        self,
        exchange: Exchange,
        symbol: Symbol,
        filters: SymbolFilters,
    ) -> None:
        # Accept but drop - keeps the Protocol contract valid without
        # surprising callers that expect register() to succeed.
        return None

    def unregister_exchange(self, exchange: Exchange) -> int:
        """No-op: the null provider holds nothing to drop."""
        return 0

    def loaded_symbols(self, exchange: Exchange) -> list[Symbol]:
        return []

    def __len__(self) -> int:
        return 0
