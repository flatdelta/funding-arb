"""All exceptions raised from inside the domain layer inherit from DomainError so upper layers can
catch a single type.
"""

from __future__ import annotations


class DomainError(Exception):
    """Base class for all domain-level errors."""


# Value object validation


class InvalidFundingIntervalError(DomainError):
    """Funding interval is not one of the supported values (1, 4, 8 hours)."""

    def __init__(self, hours: int) -> None:
        super().__init__(f"invalid funding interval: {hours}h (expected 1, 4, or 8)")
        self.hours = hours


class InvalidPercentageError(DomainError):
    """A percentage value is out of the allowed range."""


class InvalidQuantityError(DomainError):
    """A quantity is not a positive finite number."""


class InvalidSymbolError(DomainError):
    """A symbol string is malformed or empty."""


class InvalidPriceError(DomainError):
    """A price must be a positive finite decimal."""


# Position lifecycle


class InvalidPositionTransitionError(DomainError):
    """Requested state transition is not allowed from current state."""

    def __init__(self, *, current: str, requested: str) -> None:
        super().__init__(f"cannot transition position from {current!r} to {requested!r}")
        self.current = current
        self.requested = requested


class PositionAlreadyClosedError(DomainError):
    """Tried to operate on a position that has already been closed."""


# Spread / rate


class ExchangeMismatchError(DomainError):
    """Attempted to compose a spread between two quotes on the same exchange."""


class SymbolMismatchError(DomainError):
    """Attempted to compose a spread between two different symbols."""
