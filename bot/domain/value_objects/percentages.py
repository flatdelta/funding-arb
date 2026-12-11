"""Specialized percentage / ratio value objects."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import ClassVar

from bot.domain.errors import InvalidPercentageError


# Base class (not for direct use; subclasses set bounds)


@dataclass(frozen=True, slots=True, order=True)
class _BoundedFraction:
    """Shared plumbing for range-checked fraction-backed value objects."""

    fraction: Decimal

    # Subclasses override
    _MIN: ClassVar[Decimal] = Decimal("-Inf")
    _MAX: ClassVar[Decimal] = Decimal("Inf")
    _NAME: ClassVar[str] = "bounded fraction"

    def __post_init__(self) -> None:
        if not isinstance(self.fraction, Decimal):
            raise InvalidPercentageError(f"{self._NAME}: fraction must be Decimal, got {type(self.fraction).__name__}")
        if self.fraction.is_nan() or self.fraction.is_infinite():
            raise InvalidPercentageError(f"{self._NAME}: fraction must be finite")
        if not (self._MIN <= self.fraction <= self._MAX):
            raise InvalidPercentageError(
                f"{self._NAME}: fraction {self.fraction} out of range [{self._MIN}, {self._MAX}]"
            )

    @property
    def as_percent(self) -> Decimal:
        """Value in percent form (0.01 -> 1)."""
        return self.fraction * Decimal(100)

    def __str__(self) -> str:  # pragma: no cover - debug repr
        return f"{self.as_percent:.4f}%"


# Ratio: any 0..1 value (stability, scores, liquidity_score)


@dataclass(frozen=True, slots=True, order=True)
class Ratio(_BoundedFraction):
    """A value in [0, 1]. Used for:
    - rate stability fractions (0 = flaky, 1 = always positive)
    - composite scoring components
    - liquidity quality (0 = bad, 1 = max)
    """

    _MIN: ClassVar[Decimal] = Decimal(0)
    _MAX: ClassVar[Decimal] = Decimal(1)
    _NAME: ClassVar[str] = "Ratio"

    @classmethod
    def zero(cls) -> Ratio:
        return cls(Decimal(0))

    @classmethod
    def one(cls) -> Ratio:
        return cls(Decimal(1))

    @classmethod
    def from_fraction(cls, value: Decimal | int | str) -> Ratio:
        return cls(Decimal(value))

    def __add__(self, other: Ratio) -> Ratio:
        if not isinstance(other, Ratio):  # pragma: no cover - cross-type comparison protocol
            return NotImplemented
        result = self.fraction + other.fraction
        return Ratio(result)

    def __mul__(self, weight: Decimal | int) -> Ratio:
        """Scale by a non-negative scalar. Result must stay in [0, 1]."""
        if not isinstance(weight, (Decimal, int)):  # pragma: no cover - cross-type comparison protocol
            return NotImplemented
        return Ratio(self.fraction * Decimal(weight))


# FeeRate: exchange maker/taker fees


@dataclass(frozen=True, slots=True, order=True)
class FeeRate(_BoundedFraction):
    """A fee rate, bounded to [0, 1%]. Higher values would indicate a configuration bug (no spot venue
    charges more than a fraction of a percent; DEX aggregators can be ~0.5%).
    """

    _MIN: ClassVar[Decimal] = Decimal(0)
    _MAX: ClassVar[Decimal] = Decimal("0.01")
    _NAME: ClassVar[str] = "FeeRate"

    @classmethod
    def zero(cls) -> FeeRate:
        return cls(Decimal(0))

    @classmethod
    def from_fraction(cls, value: Decimal | int | str) -> FeeRate:
        return cls(Decimal(value))

    @classmethod
    def from_percent(cls, value: Decimal | int | str) -> FeeRate:
        return cls(Decimal(value) / Decimal(100))

    @classmethod
    def from_bps(cls, value: Decimal | int | str) -> FeeRate:
        """Construct from basis points (1 bps = 0.01%)."""
        return cls(Decimal(value) / Decimal(10000))

    def __add__(self, other: FeeRate) -> FeeRate:
        if not isinstance(other, FeeRate):  # pragma: no cover - cross-type comparison protocol
            return NotImplemented
        return FeeRate(self.fraction + other.fraction)


# SlippagePct: signed price divergence / entry cost


@dataclass(frozen=True, slots=True, order=True)
class SlippagePct(_BoundedFraction):
    """Signed slippage / basis divergence, bounded to [-5%, 5%]. Wider values would either be a data
    bug (cross-exchange price >5% apart suggests a symbol mismatch) or a regime where this bot
    should not be trading.
    """

    _MIN: ClassVar[Decimal] = Decimal("-0.05")
    _MAX: ClassVar[Decimal] = Decimal("0.05")
    _NAME: ClassVar[str] = "SlippagePct"

    @classmethod
    def zero(cls) -> SlippagePct:
        return cls(Decimal(0))

    @classmethod
    def from_fraction(
        cls, value: Decimal | int | str
    ) -> SlippagePct:  # pragma: no cover - alt-constructor not used in current code
        return cls(Decimal(value))

    @classmethod
    def from_percent(
        cls, value: Decimal | int | str
    ) -> SlippagePct:  # pragma: no cover - alt-constructor not used in current code
        return cls(Decimal(value) / Decimal(100))

    @property
    def abs_fraction(self) -> Decimal:
        return abs(self.fraction)

    def __neg__(self) -> SlippagePct:
        return SlippagePct(-self.fraction)


# AnnualRate: APR of funding / spread


@dataclass(frozen=True, slots=True, order=True)
class AnnualRate(_BoundedFraction):
    """Annualized percentage rate, signed, bounded to [-1000%, +1000%]. Covers realistic funding-rate
    APRs with generous headroom (600% observed).
    """

    _MIN: ClassVar[Decimal] = Decimal(-1000)
    _MAX: ClassVar[Decimal] = Decimal(1000)
    _NAME: ClassVar[str] = "AnnualRate"

    @classmethod
    def zero(cls) -> AnnualRate:
        return cls(Decimal(0))

    @classmethod
    def from_fraction(cls, value: Decimal | int | str) -> AnnualRate:
        return cls(Decimal(value))

    @classmethod
    def from_percent(cls, value: Decimal | int | str) -> AnnualRate:
        return cls(Decimal(value) / Decimal(100))

    def __neg__(self) -> AnnualRate:
        return AnnualRate(-self.fraction)

    def __add__(self, other: AnnualRate) -> AnnualRate:
        if not isinstance(other, AnnualRate):  # pragma: no cover - cross-type comparison protocol
            return NotImplemented
        return AnnualRate(self.fraction + other.fraction)

    def __sub__(self, other: AnnualRate) -> AnnualRate:
        if not isinstance(other, AnnualRate):  # pragma: no cover - cross-type comparison protocol
            return NotImplemented
        return AnnualRate(self.fraction - other.fraction)
