"""Integration spec for SqlAlchemyLedgerView on real Postgres."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from treasury.domain.capital import LedgerPosition
from treasury.infrastructure.persistence.repositories.ledger_view import SqlAlchemyLedgerView


pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 5, 22, 12, 0, tzinfo=UTC)


async def _reserve(repo, tid, *, source="lighter", dest="aster", amount="100", currency="USDC"):
    return await repo.reserve(
        transfer_id=tid,
        idempotency_key=tid,
        source_venue=source,
        dest_venue=dest,
        amount=Decimal(amount),
        currency=currency,
        reason="x",
        reservable_limit=Decimal("100000"),
        at=T0,
    )


def _view(session_factory) -> SqlAlchemyLedgerView:
    return SqlAlchemyLedgerView(session_factory)


async def test_empty_ledger_has_no_positions(session_factory) -> None:
    assert await _view(session_factory).positions() == []


async def test_reserved_transfer_reports_reserved(ledger_repo, session_factory) -> None:
    await _reserve(ledger_repo, "t-1", amount="100")
    positions = await _view(session_factory).positions()
    assert positions == [LedgerPosition("lighter", "USDC", reserved=Decimal("100"), in_flight_out=Decimal("0"))]


async def test_dispatched_transfer_moves_to_in_flight(ledger_repo, session_factory) -> None:
    await _reserve(ledger_repo, "t-1", amount="100")
    await ledger_repo.dispatch("t-1", rail_ref="wd-1", at=T0)
    (pos,) = await _view(session_factory).positions()
    assert pos.reserved == Decimal("0")
    assert pos.in_flight_out == Decimal("100")


async def test_terminal_transfers_excluded(ledger_repo, session_factory) -> None:
    # settled -> contributes to neither reserved nor in-flight -> venue drops out
    await _reserve(ledger_repo, "t-1", amount="100")
    await ledger_repo.dispatch("t-1", rail_ref="wd-1", at=T0)
    await ledger_repo.settle("t-1", observed_amount=Decimal("100"), fee=Decimal("0"), at=T0)
    assert await _view(session_factory).positions() == []


async def test_sums_and_mixes_states_per_venue(ledger_repo, session_factory) -> None:
    await _reserve(ledger_repo, "r-1", source="lighter", amount="100")
    await _reserve(ledger_repo, "r-2", source="lighter", amount="50")  # reserved 150 total
    await _reserve(ledger_repo, "d-1", source="lighter", amount="70")
    await ledger_repo.dispatch("d-1", rail_ref="wd", at=T0)  # in_flight 70
    (pos,) = await _view(session_factory).positions()
    assert pos.venue == "lighter"
    assert pos.reserved == Decimal("150")
    assert pos.in_flight_out == Decimal("70")


async def test_keyed_by_source_currency(ledger_repo, session_factory) -> None:
    await _reserve(ledger_repo, "u-1", source="lighter", currency="USDC", amount="100")
    await _reserve(ledger_repo, "t-1", source="lighter", currency="USDT", amount="40")
    await _reserve(ledger_repo, "b-1", source="bybit", currency="USDC", amount="25")
    positions = {(p.venue, p.currency): p for p in await _view(session_factory).positions()}
    assert positions[("lighter", "USDC")].reserved == Decimal("100")
    assert positions[("lighter", "USDT")].reserved == Decimal("40")
    assert positions[("bybit", "USDC")].reserved == Decimal("25")
    # destination (aster) never appears - reserved/in-flight reduce the SOURCE
    assert ("aster", "USDC") not in positions
