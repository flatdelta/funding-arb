"""Replay recorded snapshots through the same code the live poll runs."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from guardian.domain.churn import OpenLegFill, detect_churn
from guardian.domain.exposure import BookLeg, BookRead, Finding, Tolerance, VenueLeg, VenueRead, diff_exposure


@dataclass(frozen=True, slots=True)
class ReplayFixture:
    name: str
    now: datetime
    reads: tuple[VenueRead, ...]
    book: BookRead
    fills: tuple[OpenLegFill, ...]
    expect: tuple[str, ...]  # finding keys that must be raised
    note: str = ""


def _dec(value: object) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _ts(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def load_fixture(path: str | Path) -> ReplayFixture:
    raw = json.loads(Path(path).read_text())
    reads = tuple(
        VenueRead(
            venue=r["venue"],
            ok=bool(r.get("ok", True)),
            error=r.get("error"),
            legs=tuple(
                VenueLeg(
                    venue=r["venue"],
                    symbol=leg["symbol"],
                    qty=Decimal(str(leg["qty"])),
                    entry_price=_dec(leg.get("entry_price")),
                    mark_price=_dec(leg.get("mark_price")),
                )
                for leg in r.get("legs", ())
            ),
        )
        for r in raw["reads"]
    )
    book_raw = raw.get("book", {})
    book = BookRead(
        ok=bool(book_raw.get("ok", True)),
        error=book_raw.get("error"),
        legs=tuple(
            BookLeg(
                position_id=leg["position_id"],
                venue=leg["venue"],
                symbol=leg["symbol"],
                qty=Decimal(str(leg["qty"])),
            )
            for leg in book_raw.get("legs", ())
        ),
    )
    fills = tuple(
        OpenLegFill(
            symbol=f["symbol"],
            position_id=f["position_id"],
            created_at=_ts(f["created_at"]),
            position_state=f.get("position_state"),
        )
        for f in raw.get("fills", ())
    )
    return ReplayFixture(
        name=raw.get("name", Path(path).stem),
        now=_ts(raw["now"]),
        reads=reads,
        book=book,
        fills=fills,
        expect=tuple(raw.get("expect", ())),
        note=raw.get("note", ""),
    )


def replay(
    fixture: ReplayFixture,
    *,
    tolerance: Tolerance | None = None,
    churn_window: timedelta = timedelta(minutes=60),
    churn_threshold: int = 3,
) -> list[Finding]:
    findings = diff_exposure(fixture.reads, fixture.book, tolerance or Tolerance())
    findings.extend(detect_churn(fixture.fills, now=fixture.now, window=churn_window, threshold=churn_threshold))
    return findings


def missing_expectations(fixture: ReplayFixture, findings: list[Finding]) -> list[str]:
    raised = {f.key for f in findings}
    return [key for key in fixture.expect if key not in raised]
