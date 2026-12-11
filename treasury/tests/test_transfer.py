"""TDD spec for the Transfer aggregate (TransferLedger domain core)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from treasury.domain.transfer import (
    IllegalTransitionError,
    InvalidTransferError,
    Transfer,
    TransferDispatched,
    TransferFailed,
    TransferFrozen,
    TransferReleased,
    TransferReserved,
    TransferSettled,
    TransferState,
)


T0 = datetime(2026, 5, 22, 12, 0, tzinfo=UTC)


def _reserve(**over: object) -> Transfer:
    kw: dict[str, object] = {
        "transfer_id": "t-1",
        "idempotency_key": "key-1",
        "source_venue": "lighter",
        "dest_venue": "aster",
        "amount": Decimal("100"),
        "currency": "USDC",
        "reason": "fund_entry",
        "at": T0,
    }
    kw.update(over)
    return Transfer.reserve(**kw)  # type: ignore[arg-type]


# #
# Creation
def test_reserve_creates_reserved_state_and_event() -> None:
    t = _reserve()
    assert t.state is TransferState.RESERVED
    assert t.transfer_id == "t-1"
    assert t.amount == Decimal("100")
    events = t.pull_events()
    assert len(events) == 1
    ev = events[0]
    assert isinstance(ev, TransferReserved)
    assert ev.source_venue == "lighter"
    assert ev.dest_venue == "aster"
    assert ev.amount == Decimal("100")
    assert ev.currency == "USDC"
    assert ev.occurred_at == T0


def test_pull_events_clears_buffer() -> None:
    t = _reserve()
    assert len(t.pull_events()) == 1
    assert t.pull_events() == []  # second pull is empty - outbox already drained


# #
# Legal transitions
def test_reserved_to_in_flight() -> None:
    t = _reserve()
    t.pull_events()
    t.mark_dispatched(rail_ref="wd-777", at=T0)
    assert t.state is TransferState.IN_FLIGHT
    assert t.rail_ref == "wd-777"
    (ev,) = t.pull_events()
    assert isinstance(ev, TransferDispatched)
    assert ev.rail_ref == "wd-777"


def test_in_flight_to_settled_records_observed_and_fee() -> None:
    t = _reserve()
    t.mark_dispatched(rail_ref="wd-777", at=T0)
    t.pull_events()
    t.mark_settled(observed_amount=Decimal("99.95"), fee=Decimal("0.05"), at=T0)
    assert t.state is TransferState.SETTLED
    assert t.observed_amount == Decimal("99.95")
    assert t.fee == Decimal("0.05")
    (ev,) = t.pull_events()
    assert isinstance(ev, TransferSettled)
    assert ev.observed_amount == Decimal("99.95")


def test_in_flight_to_failed() -> None:
    t = _reserve()
    t.mark_dispatched(rail_ref="wd-777", at=T0)
    t.pull_events()
    t.mark_failed(reason="network", at=T0)
    assert t.state is TransferState.FAILED
    (ev,) = t.pull_events()
    assert isinstance(ev, TransferFailed)
    assert ev.reason == "network"


def test_in_flight_to_frozen() -> None:
    t = _reserve()
    t.mark_dispatched(rail_ref="wd-777", at=T0)
    t.pull_events()
    t.mark_frozen(reason="venue_withheld", at=T0)
    assert t.state is TransferState.FROZEN
    (ev,) = t.pull_events()
    assert isinstance(ev, TransferFrozen)


def test_reserved_to_released() -> None:
    t = _reserve()
    t.pull_events()
    t.release(at=T0)
    assert t.state is TransferState.RELEASED
    (ev,) = t.pull_events()
    assert isinstance(ev, TransferReleased)


def test_reserved_to_frozen_allowed() -> None:
    # a venue can withhold/halt before we even dispatch
    t = _reserve()
    t.pull_events()
    t.mark_frozen(reason="venue_maintenance", at=T0)
    assert t.state is TransferState.FROZEN


# #
# Reservation release semantics (consumed by the projection)
def test_failed_event_releases_reservation_frozen_holds() -> None:
    t = _reserve()
    t.mark_dispatched(rail_ref="x", at=T0)
    t.pull_events()
    t.mark_failed(reason="r", at=T0)
    failed = t.pull_events()[0]
    assert failed.releases_reservation is True

    t2 = _reserve()
    t2.mark_dispatched(rail_ref="x", at=T0)
    t2.pull_events()
    t2.mark_frozen(reason="r", at=T0)
    frozen = t2.pull_events()[0]
    assert frozen.releases_reservation is False


# #
# Illegal transitions
def test_reserved_cannot_settle_directly() -> None:
    t = _reserve()
    with pytest.raises(IllegalTransitionError):
        t.mark_settled(observed_amount=Decimal("100"), fee=Decimal("0"), at=T0)


def test_release_only_from_reserved() -> None:
    t = _reserve()
    t.mark_dispatched(rail_ref="x", at=T0)
    with pytest.raises(IllegalTransitionError):
        t.release(at=T0)


def test_terminal_state_rejects_further_transitions() -> None:
    t = _reserve()
    t.mark_dispatched(rail_ref="x", at=T0)
    t.mark_settled(observed_amount=Decimal("100"), fee=Decimal("0"), at=T0)
    with pytest.raises(IllegalTransitionError):
        t.mark_failed(reason="late", at=T0)


def test_illegal_transition_does_not_mutate_or_emit() -> None:
    t = _reserve()
    t.pull_events()  # drain the reserved event
    with pytest.raises(IllegalTransitionError):
        t.mark_settled(observed_amount=Decimal("100"), fee=Decimal("0"), at=T0)
    assert t.state is TransferState.RESERVED  # unchanged
    assert t.pull_events() == []  # no spurious event


# #
# Boundary / invariants
@pytest.mark.parametrize("bad", [Decimal("0"), Decimal("-5")])
def test_reserve_rejects_non_positive_amount(bad: Decimal) -> None:
    with pytest.raises(InvalidTransferError):
        _reserve(amount=bad)


def test_reserve_rejects_same_source_and_dest() -> None:
    with pytest.raises(InvalidTransferError):
        _reserve(source_venue="aster", dest_venue="aster")


def test_reserve_rejects_empty_currency() -> None:
    with pytest.raises(InvalidTransferError):
        _reserve(currency="")


# #
# Identity / terminality (read model the projection & coordinator rely on)
def test_aggregate_exposes_identity_fields() -> None:
    t = _reserve(
        idempotency_key="key-9",
        source_venue="lighter",
        dest_venue="aster",
        currency="USDC",
    )
    assert t.idempotency_key == "key-9"
    assert t.source_venue == "lighter"
    assert t.dest_venue == "aster"
    assert t.currency == "USDC"


def test_is_terminal_reflects_lifecycle() -> None:
    t = _reserve()
    assert t.is_terminal is False  # reserved is non-terminal
    t.mark_dispatched(rail_ref="x", at=T0)
    assert t.is_terminal is False  # in_flight is non-terminal
    t.mark_settled(observed_amount=Decimal("100"), fee=Decimal("0"), at=T0)
    assert t.is_terminal is True  # settled is terminal


# #
# Rehydration (repository load path)
def _rehydrate(state: TransferState, **over: object) -> Transfer:
    kw: dict[str, object] = {
        "transfer_id": "t-1",
        "idempotency_key": "key-1",
        "source_venue": "lighter",
        "dest_venue": "aster",
        "amount": Decimal("100"),
        "currency": "USDC",
        "reason": "fund_entry",
        "state": state,
        "rail_ref": None,
        "observed_amount": None,
        "fee": None,
    }
    kw.update(over)
    return Transfer.rehydrate(**kw)  # type: ignore[arg-type]


def test_rehydrate_restores_state_without_emitting_events() -> None:
    t = _rehydrate(TransferState.IN_FLIGHT, rail_ref="wd-1")
    assert t.state is TransferState.IN_FLIGHT
    assert t.rail_ref == "wd-1"
    assert t.pull_events() == []  # loading is not an event


def test_rehydrated_transfer_resumes_state_machine() -> None:
    t = _rehydrate(TransferState.IN_FLIGHT, rail_ref="wd-1")
    t.mark_settled(observed_amount=Decimal("99"), fee=Decimal("1"), at=T0)
    assert t.state is TransferState.SETTLED
    (ev,) = t.pull_events()  # only the new transition, not a replayed reserve
    assert isinstance(ev, TransferSettled)


def test_rehydrate_into_reserved_still_guards_illegal_transition() -> None:
    t = _rehydrate(TransferState.SETTLED)
    with pytest.raises(IllegalTransitionError):
        t.mark_dispatched(rail_ref="x", at=T0)


def test_is_blocked_on_predecessor_true_for_reserved_chained_hop() -> None:
    """A hop with predecessor_transfer_id set, still RESERVED -> blocked."""
    t = Transfer.reserve(
        transfer_id="hop-2",
        idempotency_key="hop-2",
        source_venue="binance",
        dest_venue="self",
        amount=Decimal("100"),
        currency="USDC",
        reason="cross_mesh",
        at=T0,
        predecessor_transfer_id="hop-1",
        chain_id="chain-x",
    )
    assert t.is_blocked_on_predecessor is True


def test_is_blocked_on_predecessor_false_for_no_predecessor() -> None:
    """Pre-B.5b transfers (single-hop, no predecessor) never block."""
    t = Transfer.reserve(
        transfer_id="single",
        idempotency_key="single",
        source_venue="binance",
        dest_venue="self",
        amount=Decimal("100"),
        currency="USDC",
        reason="rebalance",
        at=T0,
    )
    assert t.is_blocked_on_predecessor is False


def test_swap_hop_allows_same_source_dest_venue() -> None:
    """SWAP rail_kind = same-venue currency conversion; the "source != dest" guard must not reject it."""
    t = Transfer.reserve(
        transfer_id="swap",
        idempotency_key="swap",
        source_venue="binance",
        dest_venue="binance",  # same venue - would normally fail
        amount=Decimal("50"),
        currency="USDT",
        reason="swap_for_hl",
        at=T0,
        dst_currency="USDC",
        rail_kind="swap",
    )
    assert t.source_venue == t.dest_venue
    assert t.dst_currency == "USDC"
    assert t.rail_kind == "swap"


def test_resize_to_rejects_a_non_positive_amount() -> None:
    """A predecessor that delivered nothing must not silently produce a zero-amount hop the venue would
    reject anyway - fail where the number is wrong, not two layers later.
    """
    t = _reserve()
    with pytest.raises(ValueError, match="positive amount"):
        t.resize_to(Decimal(0))
    assert t.amount == Decimal("100")


def test_resize_to_refuses_to_grow_the_reservation() -> None:
    """The reservation is the ceiling: growing it would spend capital the balance check never approved."""
    t = _reserve()
    with pytest.raises(ValueError, match="may only shrink"):
        t.resize_to(Decimal("100.01"))
    assert t.amount == Decimal("100")
