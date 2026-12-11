"""The exposure diff: venues vs DB, venues vs each other, and the two zeros."""

from __future__ import annotations

from decimal import Decimal

import pytest

from guardian.domain.exposure import (
    BookLeg,
    BookRead,
    Finding,
    FindingKind,
    Tolerance,
    VenueLeg,
    VenueRead,
    diff_exposure,
)


def _leg(venue: str, symbol: str, qty: str, price: str | None = "1") -> VenueLeg:
    return VenueLeg(venue=venue, symbol=symbol, qty=Decimal(qty), mark_price=None if price is None else Decimal(price))


def _book(*legs: tuple[str, str, str]) -> BookRead:
    return BookRead(
        legs=tuple(
            BookLeg(position_id=f"p-{i}", venue=v, symbol=s, qty=Decimal(q)) for i, (v, s, q) in enumerate(legs)
        )
    )


def _kinds(findings: list[Finding]) -> list[str]:
    return [f.key for f in findings]


class TestTolerance:
    def test_exact_match(self) -> None:
        assert Tolerance().quantities_match(Decimal("10"), Decimal("10"), None)

    def test_relative_rounding_is_a_match(self) -> None:
        # SAHARA: 5480 long against 5486 short is a rounded hedge.
        assert Tolerance(rel=Decimal("0.02")).quantities_match(Decimal("5480"), Decimal("5486"), Decimal("0.05"))

    def test_dust_in_usd_is_a_match(self) -> None:
        assert Tolerance(rel=Decimal("0.01"), abs_usd=Decimal("5")).quantities_match(
            Decimal("100"), Decimal("103"), Decimal("1")
        )

    def test_dust_without_a_price_is_not_forgiven(self) -> None:
        assert not Tolerance(rel=Decimal("0.01")).quantities_match(Decimal("100"), Decimal("103"), None)

    def test_sign_flip_never_matches(self) -> None:
        assert not Tolerance().quantities_match(Decimal("5413"), Decimal("-27065"), Decimal("0.03"))

    def test_naked_requires_both_relative_and_usd_excess(self) -> None:
        tol = Tolerance(rel=Decimal("0.02"), abs_usd=Decimal("5"))
        assert not tol.is_naked(Decimal("0"), Decimal("0"), None)
        assert not tol.is_naked(Decimal("6"), Decimal("10966"), Decimal("0.05"))  # 0.05% residual
        assert not tol.is_naked(Decimal("4"), Decimal("10"), Decimal("1"))
        assert tol.is_naked(Decimal("4"), Decimal("10"), Decimal("2"))
        assert tol.is_naked(Decimal("4"), Decimal("10"), None)  # no price: relative alone decides

    def test_negative_tolerance_rejected(self) -> None:
        with pytest.raises(ValueError):
            Tolerance(rel=Decimal("-1"))


class TestVenueLegPrice:
    def test_mark_then_entry_then_none(self) -> None:
        assert VenueLeg("a", "X", Decimal(1), entry_price=Decimal(2), mark_price=Decimal(3)).price == Decimal(3)
        assert VenueLeg("a", "X", Decimal(1), entry_price=Decimal(2), mark_price=Decimal(0)).price == Decimal(2)
        assert VenueLeg("a", "X", Decimal(1)).price is None


class TestDiffMatchedBook:
    def test_hedged_and_tracked_is_silent(self) -> None:
        reads = [
            VenueRead("aster", (_leg("aster", "LABUSDT", "476", "0.5"),)),
            VenueRead("okx", (_leg("okx", "LABUSDT", "-476", "0.5"),)),
        ]
        assert diff_exposure(reads, _book(("aster", "LABUSDT", "476"), ("okx", "LABUSDT", "-476")), Tolerance()) == []

    def test_rounded_hedge_is_silent(self) -> None:
        reads = [
            VenueRead("okx", (_leg("okx", "SAHARAUSDT", "5480", "0.05"),)),
            VenueRead("aster", (_leg("aster", "SAHARAUSDT", "-5486", "0.05"),)),
        ]
        book = _book(("okx", "SAHARAUSDT", "5480"), ("aster", "SAHARAUSDT", "-5486"))
        assert diff_exposure(reads, book, Tolerance()) == []

    def test_two_positions_same_venue_symbol_are_summed(self) -> None:
        reads = [
            VenueRead("aster", (_leg("aster", "LABUSDT", "900", "0.5"),)),
            VenueRead("okx", (_leg("okx", "LABUSDT", "-900", "0.5"),)),
        ]
        book = _book(
            ("aster", "LABUSDT", "476"),
            ("okx", "LABUSDT", "-476"),
            ("aster", "LABUSDT", "424"),
            ("okx", "LABUSDT", "-424"),
        )
        assert diff_exposure(reads, book, Tolerance()) == []


class TestDiffAgainstBook:
    def test_leg_missing(self) -> None:
        reads = [VenueRead("aster", (_leg("aster", "X", "100"),)), VenueRead("binance", ())]
        findings = diff_exposure(reads, _book(("aster", "X", "100"), ("binance", "X", "-100")), Tolerance())
        assert _kinds(findings) == ["leg_missing:binance:X", "naked:*:X"]
        missing = findings[0]
        assert missing.expected == Decimal("-100") and missing.actual == Decimal(0)

    def test_qty_mismatch_carries_both_numbers_and_notional(self) -> None:
        reads = [VenueRead("aster", (_leg("aster", "X", "-27065", "0.03"),)), VenueRead("binance", ())]
        findings = diff_exposure(reads, _book(("aster", "X", "5413"), ("binance", "X", "-5413")), Tolerance())
        by_kind = {f.kind: f for f in findings}
        mismatch = by_kind[FindingKind.QTY_MISMATCH]
        assert mismatch.expected == Decimal("5413") and mismatch.actual == Decimal("-27065")
        assert mismatch.notional_usd == Decimal("974.34")
        assert FindingKind.LEG_MISSING in by_kind and FindingKind.NAKED in by_kind

    def test_untracked_position(self) -> None:
        reads = [
            VenueRead("aster", (_leg("aster", "RIFUSDT", "7373", "0.067"),)),
            VenueRead("binance", (_leg("binance", "RIFUSDT", "-7373", "0.067"),)),
        ]
        findings = diff_exposure(reads, BookRead(), Tolerance())
        assert _kinds(findings) == ["untracked:aster:RIFUSDT", "untracked:binance:RIFUSDT"]
        assert findings[0].notional_usd == Decimal("493.991")

    def test_leg_on_unread_venue_is_unverifiable_not_missing(self) -> None:
        reads = [VenueRead("aster", (_leg("aster", "X", "100"),)), VenueRead("binance", ok=False, error="timeout")]
        findings = diff_exposure(reads, _book(("aster", "X", "100"), ("binance", "X", "-100")), Tolerance())
        assert _kinds(findings) == ["venue_unreadable:binance:*"]

    def test_leg_on_unmonitored_venue_is_skipped(self) -> None:
        reads = [VenueRead("aster", (_leg("aster", "X", "100"),))]
        findings = diff_exposure(reads, _book(("aster", "X", "100"), ("phemex", "X", "-100")), Tolerance())
        # phemex is not read at all: neither missing nor naked can be judged.
        assert findings == []


class TestNaked:
    def test_naked_long_with_no_book_row(self) -> None:
        reads = [VenueRead("aster", (_leg("aster", "MRVLUSDT", "4.53", "219.7"),)), VenueRead("bybit", ())]
        findings = diff_exposure(reads, BookRead(), Tolerance())
        assert _kinds(findings) == ["untracked:aster:MRVLUSDT", "naked:*:MRVLUSDT"]
        naked = findings[1]
        assert naked.actual == Decimal("4.53")
        assert naked.notional_usd == Decimal("995.241")
        assert "aster +4.53" in naked.detail

    def test_naked_is_judged_without_a_book(self) -> None:
        reads = [
            VenueRead("aster", (_leg("aster", "X", "100", "2"),)),
            VenueRead("binance", (_leg("binance", "X", "-40", "2"),)),
        ]
        findings = diff_exposure(reads, BookRead(ok=False, error="connection refused"), Tolerance())
        assert _kinds(findings) == ["book_unavailable:*:*", "naked:*:X"]
        assert findings[1].actual == Decimal("60")

    def test_no_book_and_a_dark_venue_means_no_naked_verdict(self) -> None:
        reads = [VenueRead("aster", (_leg("aster", "X", "100", "2"),)), VenueRead("binance", ok=False, error="503")]
        findings = diff_exposure(reads, BookRead(ok=False, error="down"), Tolerance())
        assert _kinds(findings) == ["venue_unreadable:binance:*", "book_unavailable:*:*"]

    def test_naked_short_across_three_venues(self) -> None:
        reads = [
            VenueRead("a", (_leg("a", "X", "100", "1"),)),
            VenueRead("b", (_leg("b", "X", "-100", "1"),)),
            VenueRead("c", (_leg("c", "X", "-100", "1"),)),
        ]
        book = _book(("a", "X", "100"), ("b", "X", "-100"), ("c", "X", "-100"))
        findings = diff_exposure(reads, book, Tolerance())
        assert _kinds(findings) == ["naked:*:X"]
        assert findings[0].actual == Decimal("-100")

    def test_price_picks_the_max_available(self) -> None:
        reads = [
            VenueRead("a", (_leg("a", "X", "100", None),)),
            VenueRead("b", (_leg("b", "X", "-40", "3"),)),
        ]
        findings = diff_exposure(reads, BookRead(ok=False), Tolerance())
        assert findings[-1].notional_usd == Decimal("180")

    def test_venue_legs_sum_per_symbol_before_netting(self) -> None:
        # Two rows on one venue for one symbol (hedge-mode leftovers) net out.
        reads = [VenueRead("a", (_leg("a", "X", "100", "1"), _leg("a", "X", "-100", "1")))]
        assert diff_exposure(reads, BookRead(), Tolerance()) == []


class TestFindingProperties:
    def test_key_and_classes(self) -> None:
        f = Finding(kind=FindingKind.NAKED, detail="d", symbol="X")
        assert f.key == "naked:*:X"
        assert f.is_exposure and not f.is_blind
        g = Finding(kind=FindingKind.VENUE_UNREADABLE, detail="d", venue="a")
        assert g.key == "venue_unreadable:a:*"
        assert g.is_blind and not g.is_exposure
