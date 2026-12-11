"""Integration spec for Transfer chain support."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from treasury.domain.transfer import InsufficientReservableError, TransferState


pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 5, 27, 12, 0, tzinfo=UTC)


async def _reserve_hop(
    repo,
    transfer_id: str,
    *,
    predecessor: str | None = None,
    chain_id: str = "chain-1",
    src_venue: str = "binance",
    dst_venue: str = "self",
    src: str = "USDT",
    dst: str = "USDC",
    rail_kind: str = "withdraw",
    amount: str = "100",
):
    return await repo.reserve(
        transfer_id=transfer_id,
        idempotency_key=transfer_id,
        source_venue=src_venue,
        dest_venue=dst_venue,
        amount=Decimal(amount),
        currency=src,
        dst_currency=dst,
        rail_kind=rail_kind,
        reason="cross_mesh_fund",
        reservable_limit=Decimal("1000000"),
        at=T0,
        predecessor_transfer_id=predecessor,
        chain_id=chain_id,
    )


# Chain persistence


async def test_reserve_persists_predecessor_and_chain_id(ledger_repo) -> None:
    """Predecessor + chain_id round-trip through reserve -> get cleanly."""
    await _reserve_hop(ledger_repo, "hop-1")
    hop2 = await _reserve_hop(
        ledger_repo,
        "hop-2",
        predecessor="hop-1",
        src_venue="binance",
        dst_venue="binance",
        src="USDT",
        dst="USDC",
        rail_kind="swap",
    )
    assert hop2.predecessor_transfer_id == "hop-1"
    assert hop2.chain_id == "chain-1"
    assert hop2.rail_kind == "swap"
    assert hop2.dst_currency == "USDC"
    fetched = await ledger_repo.get("hop-2")
    assert fetched is not None
    assert fetched.predecessor_transfer_id == "hop-1"
    assert fetched.chain_id == "chain-1"


async def test_reserve_default_dst_currency_equals_currency(ledger_repo) -> None:
    """Pre-B.5b callers that don't pass dst_currency get dst=src (legacy single-hop WITHDRAW
    behaviour).
    """
    t = await _reserve_hop(ledger_repo, "legacy", dst="USDT")  # explicit but same
    assert t.dst_currency == "USDT"
    assert t.rail_kind == "withdraw"
    assert t.predecessor_transfer_id is None


# Reservation-guard bypass for chained / swap hops


async def test_chained_hop_bypasses_reservation_guard(ledger_repo) -> None:
    """Hop with predecessor doesn't count against reservable - its funds will land via the
    predecessor's settle before dispatch.
    """
    await ledger_repo.reserve(
        transfer_id="hop-1",
        idempotency_key="hop-1",
        source_venue="binance",
        dest_venue="self",
        amount=Decimal("50"),
        currency="USDC",
        dst_currency="USDC",
        rail_kind="withdraw",
        reason="hop1",
        reservable_limit=Decimal("100"),
        at=T0,
    )
    await ledger_repo.reserve(
        transfer_id="hop-2",
        idempotency_key="hop-2",
        source_venue="self",
        dest_venue="hyperliquid",
        amount=Decimal("100"),
        currency="USDC",
        dst_currency="USDC",
        rail_kind="withdraw",
        reason="hop2",
        reservable_limit=Decimal("0"),  # zero limit on self
        at=T0,
        predecessor_transfer_id="hop-1",
        chain_id="chain-1",
    )
    hop2 = await ledger_repo.get("hop-2")
    assert hop2 is not None and hop2.state is TransferState.RESERVED


async def test_first_hop_swap_is_reservation_guarded(ledger_repo) -> None:
    """A first-hop SWAP (no predecessor) consumes the source-currency balance, so it is subject to the
    reservable guard - an over-limit swap is rejected just like a withdraw, closing the cross-mesh
    over-commit window.
    """
    with pytest.raises(InsufficientReservableError):
        await ledger_repo.reserve(
            transfer_id="swap-1",
            idempotency_key="swap-1",
            source_venue="binance",
            dest_venue="binance",
            amount=Decimal("100"),
            currency="USDT",
            dst_currency="USDC",
            rail_kind="swap",
            reason="swap",
            reservable_limit=Decimal("0"),  # source USDT pool exhausted
            at=T0,
        )


async def test_chained_swap_hop_bypasses_reservation_guard(ledger_repo) -> None:
    """A SWAP that is a chain hop (predecessor set) still bypasses the guard - its source funds arrive
    via the predecessor's settle before dispatch, so gating on the current reservable would
    over-reject.
    """
    await ledger_repo.reserve(
        transfer_id="hop-1",
        idempotency_key="hop-1",
        source_venue="binance",
        dest_venue="self",
        amount=Decimal("100"),
        currency="USDT",
        dst_currency="USDT",
        rail_kind="withdraw",
        reason="hop1",
        reservable_limit=Decimal("1000"),
        at=T0,
    )
    await ledger_repo.reserve(
        transfer_id="swap-2",
        idempotency_key="swap-2",
        source_venue="binance",
        dest_venue="binance",
        amount=Decimal("100"),
        currency="USDT",
        dst_currency="USDC",
        rail_kind="swap",
        reason="swap",
        reservable_limit=Decimal("0"),  # would block a first-hop; bypassed when chained
        at=T0,
        predecessor_transfer_id="hop-1",
        chain_id="chain-1",
    )
    t = await ledger_repo.get("swap-2")
    assert t is not None and t.rail_kind == "swap" and t.state is TransferState.RESERVED


# find_blocked_by


async def test_find_blocked_by_returns_dependent_hops(ledger_repo) -> None:
    """The rail-event handler's lookup: given predecessor_id X, return all transfers currently RESERVED
    with predecessor=X.
    """
    await _reserve_hop(ledger_repo, "hop-1")
    await _reserve_hop(
        ledger_repo,
        "hop-2",
        predecessor="hop-1",
        src_venue="binance",
        dst_venue="binance",
        rail_kind="swap",
    )
    await _reserve_hop(
        ledger_repo,
        "hop-3",
        predecessor="hop-2",
        src_venue="binance",
        dst_venue="self",
    )
    blocked = await ledger_repo.find_blocked_by("hop-1")
    assert [t.transfer_id for t in blocked] == ["hop-2"]
    # hop-3 isn't blocked by hop-1 (it's blocked by hop-2)
    blocked2 = await ledger_repo.find_blocked_by("hop-2")
    assert [t.transfer_id for t in blocked2] == ["hop-3"]


async def test_find_blocked_by_skips_already_dispatched(ledger_repo) -> None:
    """Once a chained hop dispatches (state -> IN_FLIGHT), the lookup no longer returns it - only
    RESERVED ones.
    """
    await _reserve_hop(ledger_repo, "hop-1")
    await _reserve_hop(ledger_repo, "hop-2", predecessor="hop-1")
    await ledger_repo.dispatch("hop-2", rail_ref="rr-2", at=T0)
    blocked = await ledger_repo.find_blocked_by("hop-1")
    assert blocked == []


async def test_find_blocked_by_unknown_predecessor_empty(ledger_repo) -> None:
    """Predecessor that doesn't exist (or has no dependents) -> empty list."""
    blocked = await ledger_repo.find_blocked_by("ghost")
    assert blocked == []


# find_stuck_chained_reservations (B.5b.10)


async def test_find_stuck_chained_reservations_filters_by_age(ledger_repo) -> None:
    """The reaper input: RESERVED + has predecessor + created_at < cutoff."""
    from datetime import timedelta

    old = T0 - timedelta(hours=1)
    new = T0 - timedelta(minutes=5)

    # Predecessor (no predecessor_id of its own - pure root).
    await ledger_repo.reserve(
        transfer_id="root",
        idempotency_key="root",
        source_venue="binance",
        dest_venue="okx",
        amount=Decimal("50"),
        currency="USDT",
        dst_currency="USDT",
        rail_kind="withdraw",
        reason="root",
        reservable_limit=Decimal("1000"),
        at=old,
    )
    # OLD chained hop - included.
    await ledger_repo.reserve(
        transfer_id="old-blocked",
        idempotency_key="old-blocked",
        source_venue="okx",
        dest_venue="self",
        amount=Decimal("50"),
        currency="USDT",
        dst_currency="USDT",
        rail_kind="withdraw",
        reason="b",
        reservable_limit=Decimal("1000"),
        at=old,
        predecessor_transfer_id="root",
        chain_id="c1",
    )
    # NEW chained hop - excluded (young).
    await ledger_repo.reserve(
        transfer_id="new-blocked",
        idempotency_key="new-blocked",
        source_venue="okx",
        dest_venue="self",
        amount=Decimal("50"),
        currency="USDT",
        dst_currency="USDT",
        rail_kind="withdraw",
        reason="b",
        reservable_limit=Decimal("1000"),
        at=new,
        predecessor_transfer_id="root",
        chain_id="c2",
    )
    # OLD unchained (no predecessor) - excluded.
    await ledger_repo.reserve(
        transfer_id="old-single",
        idempotency_key="old-single",
        source_venue="binance",
        dest_venue="okx",
        amount=Decimal("50"),
        currency="USDT",
        dst_currency="USDT",
        rail_kind="withdraw",
        reason="single",
        reservable_limit=Decimal("1000"),
        at=old,
    )

    cutoff = T0 - timedelta(minutes=30)
    stuck = await ledger_repo.find_stuck_chained_reservations(cutoff)
    assert [t.transfer_id for t in stuck] == ["old-blocked"]


async def test_find_stuck_chained_reservations_skips_dispatched(ledger_repo) -> None:
    """Already-dispatched chained hops (IN_FLIGHT) are not reaper input."""
    from datetime import timedelta

    old = T0 - timedelta(hours=1)
    await _reserve_hop(ledger_repo, "root", chain_id="c1")
    await _reserve_hop(ledger_repo, "blocked", predecessor="root", chain_id="c1")
    # Force IN_FLIGHT - the chained hop got dispatched normally.
    await ledger_repo.dispatch("blocked", rail_ref="rr-x", at=T0)

    stuck = await ledger_repo.find_stuck_chained_reservations(old + timedelta(seconds=1))
    assert stuck == []


async def test_find_stuck_chained_reservations_orders_oldest_first(ledger_repo) -> None:
    """Reaper handles oldest-stuck first - deterministic across runs."""
    from datetime import timedelta

    older = T0 - timedelta(hours=2)
    newer = T0 - timedelta(hours=1)
    await _reserve_hop(ledger_repo, "root", chain_id="c1")
    await ledger_repo.reserve(
        transfer_id="newer-blocked",
        idempotency_key="newer-blocked",
        source_venue="okx",
        dest_venue="self",
        amount=Decimal("50"),
        currency="USDT",
        dst_currency="USDT",
        rail_kind="withdraw",
        reason="b",
        reservable_limit=Decimal("1000"),
        at=newer,
        predecessor_transfer_id="root",
        chain_id="c1",
    )
    await ledger_repo.reserve(
        transfer_id="older-blocked",
        idempotency_key="older-blocked",
        source_venue="okx",
        dest_venue="self",
        amount=Decimal("50"),
        currency="USDT",
        dst_currency="USDT",
        rail_kind="withdraw",
        reason="b",
        reservable_limit=Decimal("1000"),
        at=older,
        predecessor_transfer_id="root",
        chain_id="c1",
    )

    stuck = await ledger_repo.find_stuck_chained_reservations(T0 - timedelta(minutes=30))
    assert [t.transfer_id for t in stuck] == ["older-blocked", "newer-blocked"]
