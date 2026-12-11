"""Integration spec for SqlAlchemyTransferRepository on real Postgres."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from treasury.domain.transfer import InsufficientReservableError, TransferState


pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 5, 22, 12, 0, tzinfo=UTC)


async def _reserve(repo, **over):
    kw = {
        "transfer_id": "t-1",
        "idempotency_key": "key-1",
        "source_venue": "lighter",
        "dest_venue": "aster",
        "amount": Decimal("100"),
        "currency": "USDC",
        "reason": "fund_entry",
        "reservable_limit": Decimal("150"),
        "at": T0,
    }
    kw.update(over)
    return await repo.reserve(**kw)


# #
# Outbox atomicity
async def test_reserve_persists_transfer_and_outbox_event(ledger_repo) -> None:
    t = await _reserve(ledger_repo)
    assert t.state is TransferState.RESERVED

    loaded = await ledger_repo.get("t-1")
    assert loaded is not None
    assert loaded.state is TransferState.RESERVED
    assert loaded.amount == Decimal("100")

    events = await ledger_repo.load_events("t-1")
    assert [e.type for e in events] == ["TransferReserved"]
    assert events[0].seq == 0


async def test_lifecycle_persisted_with_ordered_events(ledger_repo) -> None:
    await _reserve(ledger_repo)
    await ledger_repo.dispatch("t-1", rail_ref="wd-777", at=T0)
    await ledger_repo.settle("t-1", observed_amount=Decimal("99.95"), fee=Decimal("0.05"), at=T0)

    loaded = await ledger_repo.get("t-1")
    assert loaded.state is TransferState.SETTLED
    assert loaded.rail_ref == "wd-777"
    assert loaded.observed_amount == Decimal("99.95")

    events = await ledger_repo.load_events("t-1")
    assert [e.type for e in events] == ["TransferReserved", "TransferDispatched", "TransferSettled"]
    assert [e.seq for e in events] == [0, 1, 2]  # contiguous, ordered


# #
# Reservation guard
async def test_reserve_rejects_over_reservable_and_writes_nothing(ledger_repo) -> None:
    with pytest.raises(InsufficientReservableError):
        await _reserve(ledger_repo, amount=Decimal("200"), reservable_limit=Decimal("150"))

    assert await ledger_repo.get("t-1") is None  # nothing persisted
    assert await ledger_repo.reserved_total("lighter", "USDC") == Decimal("0")


async def test_idempotent_reserve_returns_existing_no_double(ledger_repo) -> None:
    first = await _reserve(ledger_repo)
    second = await _reserve(ledger_repo)  # same idempotency_key

    assert second.transfer_id == first.transfer_id
    events = await ledger_repo.load_events("t-1")
    assert len(events) == 1  # no duplicate reservation / event
    assert await ledger_repo.reserved_total("lighter", "USDC") == Decimal("100")


async def test_leaving_reserved_frees_reservable(ledger_repo) -> None:
    await _reserve(ledger_repo, transfer_id="a", idempotency_key="ka")
    # second reserve would breach the limit while A still reserved
    with pytest.raises(InsufficientReservableError):
        await _reserve(ledger_repo, transfer_id="b", idempotency_key="kb")
    # dispatching A moves it out of 'reserved' -> frees the budget
    await ledger_repo.dispatch("a", rail_ref="wd-1", at=T0)
    assert await ledger_repo.reserved_total("lighter", "USDC") == Decimal("0")
    # now B fits
    b = await _reserve(ledger_repo, transfer_id="b", idempotency_key="kb")
    assert b.state is TransferState.RESERVED


# #
# #
async def test_concurrent_reserve_serializes_exactly_one_wins(ledger_repo) -> None:
    # two reserves of 100 against a 150 limit: together they breach it
    async def attempt(tid: str, key: str) -> str:
        try:
            await _reserve(ledger_repo, transfer_id=tid, idempotency_key=key, amount=Decimal("100"))
            return "ok"
        except InsufficientReservableError:
            return "rejected"

    results = await asyncio.gather(attempt("a", "ka"), attempt("b", "kb"))
    assert sorted(results) == ["ok", "rejected"]  # never both ok
    assert await ledger_repo.reserved_total("lighter", "USDC") == Decimal("100")


# #
# Durability / recovery
async def test_in_flight_recoverable_via_fresh_repo(ledger_repo, fresh_repo) -> None:
    await _reserve(ledger_repo)
    await ledger_repo.dispatch("t-1", rail_ref="wd-777", at=T0)

    # a brand-new repo/session (simulating a process restart) sees the
    # in-flight transfer and can resume it - money is never forgotten.
    recovered = await fresh_repo.get("t-1")
    assert recovered.state is TransferState.IN_FLIGHT
    assert recovered.rail_ref == "wd-777"

    await fresh_repo.settle("t-1", observed_amount=Decimal("100"), fee=Decimal("0"), at=T0)
    events = await fresh_repo.load_events("t-1")
    assert [e.type for e in events] == ["TransferReserved", "TransferDispatched", "TransferSettled"]


# #
# Remaining transitions persisted
async def test_fail_persisted(ledger_repo) -> None:
    await _reserve(ledger_repo)
    await ledger_repo.dispatch("t-1", rail_ref="x", at=T0)
    await ledger_repo.fail("t-1", reason="network", at=T0)
    assert (await ledger_repo.get("t-1")).state is TransferState.FAILED


async def test_release_persisted_and_frees_reservable(ledger_repo) -> None:
    await _reserve(ledger_repo)
    assert await ledger_repo.reserved_total("lighter", "USDC") == Decimal("100")
    await ledger_repo.release("t-1", at=T0)
    assert (await ledger_repo.get("t-1")).state is TransferState.RELEASED
    assert await ledger_repo.reserved_total("lighter", "USDC") == Decimal("0")


async def test_resize_persisted_and_lowers_the_reservation(ledger_repo) -> None:
    """A chain hop is planned at par and re-sized to what its predecessor actually delivered; the freed
    difference must stop counting against reservable capital, or the next chain is planned against
    money that was never spent.
    """
    await _reserve(ledger_repo)
    resized = await ledger_repo.resize("t-1", amount=Decimal("87.5"), at=T0)
    assert resized.amount == Decimal("87.5")
    assert (await ledger_repo.get("t-1")).amount == Decimal("87.5")
    assert await ledger_repo.reserved_total("lighter", "USDC") == Decimal("87.5")


async def test_freeze_persisted(ledger_repo) -> None:
    await _reserve(ledger_repo)
    await ledger_repo.dispatch("t-1", rail_ref="x", at=T0)
    await ledger_repo.freeze("t-1", reason="venue_withheld", at=T0)
    assert (await ledger_repo.get("t-1")).state is TransferState.FROZEN


async def test_transition_on_unknown_transfer_raises(ledger_repo) -> None:
    from treasury.domain.transfer import TransferNotFoundError

    with pytest.raises(TransferNotFoundError):
        await ledger_repo.dispatch("nope", rail_ref="x", at=T0)


# #
# #
async def test_has_active_inbound_sees_reserved_and_in_flight_only(ledger_repo) -> None:
    assert not await ledger_repo.has_active_inbound("aster")

    await _reserve(ledger_repo)  # reserved -> counts
    assert await ledger_repo.has_active_inbound("aster")
    assert not await ledger_repo.has_active_inbound("binance")  # per-destination

    await ledger_repo.dispatch("t-1", rail_ref="0xabc", at=T0)  # in_flight -> still counts
    assert await ledger_repo.has_active_inbound("aster")

    await ledger_repo.settle("t-1", observed_amount=Decimal("99"), fee=Decimal("1"), at=T0)
    assert not await ledger_repo.has_active_inbound("aster")  # terminal -> clear
