"""InMemorySymbolFiltersProvider - trivial dict-backed implementation."""

from __future__ import annotations

from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.domain.value_objects.symbol_filters import SymbolFilters


class InMemorySymbolFiltersProvider(SymbolFiltersProvider):
    """Dict-backed SymbolFiltersProvider. One process, one registry."""

    def __init__(self) -> None:
        self._data: dict[tuple[Exchange, Symbol], SymbolFilters] = {}

    def get(self, exchange: Exchange, symbol: Symbol) -> SymbolFilters | None:
        return self._data.get((exchange, symbol))

    def register(
        self,
        exchange: Exchange,
        symbol: Symbol,
        filters: SymbolFilters,
    ) -> None:
        self._data[(exchange, symbol)] = filters

    def unregister_exchange(self, exchange: Exchange) -> int:
        """Drop all entries for `exchange`. Returns count removed."""
        keys_to_remove = [k for k in self._data if k[0] == exchange]
        for k in keys_to_remove:
            del self._data[k]
        return len(keys_to_remove)

    def loaded_symbols(self, exchange: Exchange) -> list[Symbol]:
        return [sym for (exch, sym) in self._data if exch == exchange]

    def __len__(self) -> int:
        """Total (exchange, symbol) entries - useful in startup logs."""
        return len(self._data)
