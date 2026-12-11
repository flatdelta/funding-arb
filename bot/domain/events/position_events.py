"""Concrete domain events for the Position aggregate lifecycle."""

from __future__ import annotations

from dataclasses import dataclass

from bot.domain.events.base import DomainEvent
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.symbol import ExchangePair, Symbol


# Forward reference for position identity; defined in entities.position We
# import lazily below to avoid a circular import at module import time.
@dataclass(frozen=True, slots=True, kw_only=True)
class PositionOpened(DomainEvent):
    """A hedged position has been successfully opened on both legs."""

    position_id: str  # PositionId.value - kept as str to avoid domain circular import
    symbol: Symbol
    pair: ExchangePair
    long_entry_price: Price
    short_entry_price: Price
    long_quantity: Quantity
    short_quantity: Quantity
    entry_slippage: SlippagePct


@dataclass(frozen=True, slots=True, kw_only=True)
class PositionClosed(DomainEvent):
    """A hedged position has been closed on both legs."""

    position_id: str
    symbol: Symbol
    reason: str  # ExitReason.value - kept as str to avoid cross-module import
    long_exit_price: Price
    short_exit_price: Price
    basis_pnl: Money
    funding_received: Money
    fees_paid: Money
    realized_pnl: Money

    def __post_init__(self) -> None:
        expected = self.basis_pnl + self.funding_received - self.fees_paid
        if expected != self.realized_pnl:
            raise ValueError(
                "PositionClosed inconsistent: "
                f"basis({self.basis_pnl}) + fund({self.funding_received}) "
                f"- fees({self.fees_paid}) = {expected}, "
                f"but realized_pnl = {self.realized_pnl}"
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class BasisDiverged(DomainEvent):
    """The price spread between the two legs has exceeded the configured threshold. Not all of these
    result in a close - the policy layer decides.
    """

    position_id: str
    symbol: Symbol
    current_basis: SlippagePct
    threshold: SlippagePct


@dataclass(frozen=True, slots=True, kw_only=True)
class FundingAccrued(DomainEvent):
    """A funding payment has been credited or debited on one of the legs."""

    position_id: str
    symbol: Symbol
    exchange: str
    amount: Money  # signed: positive = received, negative = paid
