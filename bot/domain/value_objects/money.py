"""Money and Quantity value objects."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.domain.errors import InvalidQuantityError


@dataclass(frozen=True, slots=True, order=True)
class Money:
    """A signed monetary amount, assumed USD (single-currency system)."""

    amount: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal):
            raise InvalidQuantityError(f"amount must be Decimal, got {type(self.amount).__name__}")
        if self.amount.is_nan() or self.amount.is_infinite():
            raise InvalidQuantityError("amount must be finite")

    @classmethod
    def zero(cls) -> Money:
        return cls(Decimal(0))

    @classmethod
    def usd(cls, value: Decimal | int | str) -> Money:
        return cls(Decimal(value))

    def __add__(self, other: Money) -> Money:
        if not isinstance(other, Money):  # pragma: no cover - cross-type comparison protocol
            return NotImplemented
        return Money(self.amount + other.amount)

    def __sub__(self, other: Money) -> Money:
        if not isinstance(other, Money):  # pragma: no cover - cross-type comparison protocol
            return NotImplemented
        return Money(self.amount - other.amount)

    def __neg__(self) -> Money:
        return Money(-self.amount)

    def __str__(self) -> str:
        return f"${self.amount:.4f}"


@dataclass(frozen=True, slots=True, order=True)
class Quantity:
    """A signed asset quantity. Positive = long, negative = short, 0 = flat."""

    value: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.value, Decimal):  # pragma: no cover - type guard; callers always pass Decimal
            raise InvalidQuantityError(f"value must be Decimal, got {type(self.value).__name__}")
        if self.value.is_nan() or self.value.is_infinite():
            raise InvalidQuantityError("value must be finite")

    @classmethod
    def zero(cls) -> Quantity:
        return cls(Decimal(0))

    @property
    def is_long(self) -> bool:
        return self.value > 0

    @property
    def is_short(self) -> bool:
        return self.value < 0

    @property
    def is_flat(self) -> bool:
        return self.value == 0

    @property
    def abs(self) -> Decimal:
        return abs(self.value)

    def __neg__(self) -> Quantity:
        return Quantity(-self.value)

    def __str__(self) -> str:
        sign = "+" if self.value >= 0 else ""
        return f"{sign}{self.value}"


@dataclass(frozen=True, slots=True, order=True)
class Price:
    """A positive asset price (in quote currency)."""

    value: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.value, Decimal):  # pragma: no cover - type guard; callers always pass Decimal
            raise InvalidQuantityError(f"price must be Decimal, got {type(self.value).__name__}")
        if self.value.is_nan() or self.value.is_infinite():
            raise InvalidQuantityError("price must be finite")
        if self.value <= 0:
            raise InvalidQuantityError(f"price must be positive, got {self.value}")

    @classmethod
    def of(cls, value: Decimal | int | str) -> Price:
        return cls(Decimal(value))

    def notional(self, quantity: Quantity) -> Money:
        """USD notional value of `quantity` at this price."""
        return Money(self.value * quantity.abs)

    def __str__(self) -> str:
        return f"{self.value}"
