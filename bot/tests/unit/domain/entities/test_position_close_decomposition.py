"""Regression tests for the basis/funding/fees decomposition contract."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.domain.entities.position import Position
from bot.domain.entities.position_types import ExitReason
from bot.domain.events.position_events import PositionClosed
from bot.domain.value_objects.money import Money, Price
from bot.domain.value_objects.symbol import Symbol
from bot.tests.unit.domain.entities._builders import (
    make_entry_slippage,
    make_long_fill,
    make_pair,
    make_position,
    make_short_fill,
)


# Helpers


OPENED_AT = datetime(2026, 4, 23, 9, 28, tzinfo=UTC)
CLOSED_AT = datetime(2026, 4, 23, 11, 48, tzinfo=UTC)


def _open_chip_like(
    *,
    long_ex: str = "aster",
    short_ex: str = "okx",
    long_entry: str = "0.10629",
    short_entry: str = "0.1064",
    qty: str = "5616.662766206412",
    symbol: str = "CHIPUSDT",
) -> Position:
    pair = make_pair(long_ex=long_ex, short_ex=short_ex)
    pos = make_position(symbol=symbol, pair=pair)
    pos.open(
        long_fill=make_long_fill(exchange=long_ex, qty=qty, price=long_entry),
        short_fill=make_short_fill(exchange=short_ex, qty="-" + qty, price=short_entry),
        entry_slippage=make_entry_slippage("0.1"),
        occurred_at=OPENED_AT,
    )
    return pos


# Position.basis_pnl() tests


class TestBasisPnl:
    def test_returns_zero_before_close(self) -> None:
        pos = _open_chip_like()
        assert pos.basis_pnl() == Money.zero()

    def test_matches_production_chip_numbers(self) -> None:
        pos = _open_chip_like()
        # Record some fees and funding to make sure basis_pnl() excludes them.
        pos.record_fees(
            amount=Money(Decimal("1.1158")),
            occurred_at=CLOSED_AT,
        )
        pos.accrue_funding(
            exchange="aster",
            amount=Money(Decimal("0.0384")),
            occurred_at=datetime(2026, 4, 23, 10, 0, tzinfo=UTC),
        )
        pos.close(
            long_exit_price=Price.of("0.1023"),
            short_exit_price=Price.of("0.10319"),
            reason=ExitReason.BASIS_DIVERGED,
            occurred_at=CLOSED_AT,
        )

        basis = pos.basis_pnl().amount
        assert basis.quantize(Decimal("0.0001")) == Decimal("-4.3810")

    def test_invariant_basis_plus_funding_minus_fees_equals_realized(self) -> None:
        """PLAY-like scenario: large positive basis move, meaningful funding."""
        pos = _open_chip_like(
            long_ex="binance",
            short_ex="aster",
            long_entry="0.11787",
            short_entry="0.11766",
            qty="5094.243504839531",
            symbol="PLAYUSDT",
        )
        pos.record_fees(
            amount=Money(Decimal("0.550")),  # entry fees
            occurred_at=datetime(2026, 4, 22, 23, 25, tzinfo=UTC),
        )
        pos.accrue_funding(
            exchange="binance",
            amount=Money(Decimal("1.5653")),
            occurred_at=datetime(2026, 4, 23, 8, 0, tzinfo=UTC),
        )
        pos.record_fees(
            amount=Money(Decimal("0.550")),  # exit fees
            occurred_at=datetime(2026, 4, 23, 19, 37, tzinfo=UTC),
        )
        pos.close(
            long_exit_price=Price.of("0.13618"),
            short_exit_price=Price.of("0.13643"),
            reason=ExitReason.BASIS_DIVERGED,
            occurred_at=datetime(2026, 4, 23, 19, 37, tzinfo=UTC),
        )

        # The contract that the whole feature relies on.
        expected = pos.basis_pnl() + pos.funding_received - pos.fees_paid
        assert pos.realized_pnl() == expected


# PositionClosed event invariant tests


class TestPositionClosedInvariant:
    def _make_event(
        self,
        *,
        basis: str,
        funding: str,
        fees: str,
        realized: str,
    ) -> PositionClosed:
        return PositionClosed(
            occurred_at=CLOSED_AT,
            position_id="test",
            symbol=Symbol("CHIPUSDT"),
            reason="basis_diverged",
            long_exit_price=Price.of("0.1023"),
            short_exit_price=Price.of("0.10319"),
            basis_pnl=Money(Decimal(basis)),
            funding_received=Money(Decimal(funding)),
            fees_paid=Money(Decimal(fees)),
            realized_pnl=Money(Decimal(realized)),
        )

    def test_consistent_values_accepted(self) -> None:
        # -4.38 + 0.04 - 1.12 = -5.46 (the real CHIP case)
        event = self._make_event(
            basis="-4.38",
            funding="0.04",
            fees="1.12",
            realized="-5.46",
        )
        assert event.basis_pnl.amount == Decimal("-4.38")
        assert event.realized_pnl.amount == Decimal("-5.46")

    def test_zero_event_accepted(self) -> None:
        # 0 + 0 - 0 = 0 - default safe fixture
        self._make_event(basis="0", funding="0", fees="0", realized="0")

    def test_inconsistent_realized_pnl_rejected(self) -> None:
        # Simulates the old bug: "realized_pnl" arrives with full NET while
        # fees_paid only reflects exit fees.
        with pytest.raises(ValueError, match="PositionClosed inconsistent"):
            self._make_event(
                basis="-4.38",
                funding="0.04",
                fees="0.57",  # only exit fees - WRONG
                realized="-5.46",  # NET computed with full fees
            )

    def test_missing_fees_rejected(self) -> None:
        # realized_pnl doesn't subtract fees -> inconsistent
        with pytest.raises(ValueError, match="PositionClosed inconsistent"):
            self._make_event(
                basis="-4.38",
                funding="0.04",
                fees="1.12",
                realized="-4.34",  # forgot to subtract fees
            )

    def test_event_reflects_position_close_output(self) -> None:
        """Cross-check: the event emitted by Position.close() must satisfy its own invariant."""
        pos = _open_chip_like()
        pos.record_fees(
            amount=Money(Decimal("1.1158")),
            occurred_at=CLOSED_AT,
        )
        pos.accrue_funding(
            exchange="aster",
            amount=Money(Decimal("0.0384")),
            occurred_at=datetime(2026, 4, 23, 10, 0, tzinfo=UTC),
        )
        pos.close(
            long_exit_price=Price.of("0.1023"),
            short_exit_price=Price.of("0.10319"),
            reason=ExitReason.BASIS_DIVERGED,
            occurred_at=CLOSED_AT,
        )

        events = pos.pull_events()
        closed_events = [e for e in events if isinstance(e, PositionClosed)]
        assert len(closed_events) == 1
        ev = closed_events[0]

        # __post_init__ already validated the invariant; if this dataclass was
        # successfully constructed we know it holds.
        assert ev.basis_pnl == pos.basis_pnl()
        assert ev.funding_received == pos.funding_received
        assert ev.fees_paid == pos.fees_paid
        assert ev.realized_pnl == pos.realized_pnl()
