"""Value objects - immutable, equal-by-value, stateless."""

from bot.domain.value_objects.funding_rate import FundingRate
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import (
    AnnualRate,
    FeeRate,
    Ratio,
    SlippagePct,
)
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.spread import Spread
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol


__all__ = [
    "AnnualRate",
    "Exchange",
    "ExchangeKind",
    "ExchangePair",
    "FeeRate",
    "FundingRate",
    "Money",
    "Price",
    "Quantity",
    "Ratio",
    "Side",
    "SlippagePct",
    "Spread",
    "Symbol",
]
