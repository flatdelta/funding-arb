"""Identity value objects for markets."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from bot.domain.errors import ExchangeMismatchError, InvalidSymbolError


class ExchangeKind(StrEnum):
    DEX = "dex"
    CEX = "cex"


@dataclass(frozen=True, slots=True, order=True)
class Symbol:
    """Trading pair ticker, e.g. 'BTCUSDT'."""

    value: str

    def __post_init__(self) -> None:
        if not self.value or not self.value.strip():
            raise InvalidSymbolError("symbol must be non-empty")
        normalized = self.value.strip().upper()
        # object.__setattr__ because dataclass is frozen
        object.__setattr__(self, "value", normalized)

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True, order=True)
class Exchange:
    """Exchange identifier, e.g. 'binance'."""

    name: str

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise InvalidSymbolError("exchange name must be non-empty")
        object.__setattr__(self, "name", self.name.strip().lower())

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True, slots=True)
class ExchangePair:
    """A directional pair of exchanges for a hedged position."""

    long_exchange: Exchange
    short_exchange: Exchange
    dex_side: ExchangeKind | None  # vestigial; None = homogeneous pair

    def __post_init__(self) -> None:
        if self.long_exchange == self.short_exchange:
            raise ExchangeMismatchError(f"long and short exchange must differ (got {self.long_exchange})")

    def __str__(self) -> str:  # pragma: no cover - debug repr
        return f"{self.long_exchange}->long / {self.short_exchange}->short"

    @classmethod
    def build_all(
        cls,
        *,
        dex_exchanges: tuple[Exchange, ...],
        cex_exchanges: tuple[Exchange, ...],
        allow_cex_cex: bool = False,
    ) -> list[ExchangePair]:
        """Generate the directional pair universe. the one place pairs are born - bot scan and
        backtester both call here, which is what keeps their universes identical by construction.
        """
        pairs: list[ExchangePair] = []
        for dex in dex_exchanges:
            for cex in cex_exchanges:
                pairs.append(cls(long_exchange=dex, short_exchange=cex, dex_side=ExchangeKind.DEX))
                pairs.append(cls(long_exchange=cex, short_exchange=dex, dex_side=ExchangeKind.DEX))
        if allow_cex_cex:
            pairs.extend(
                cls(long_exchange=a, short_exchange=b, dex_side=None)
                for a in cex_exchanges
                for b in cex_exchanges
                if a != b
            )
        return pairs
