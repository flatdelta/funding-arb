"""mirror-lifecycle: follow live, decide nothing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from bot.application.ports.comparison_recorder import LiveSnapshot
from bot.application.ports.mirrored_execution import (
    LiveMirrorIdentity,
    MirrorClosed,
    MirrorOpened,
    Unquotable,
)
from bot.application.use_cases.mirror_lifecycle import MirrorEvent, MirrorLifecycle


_AT = datetime(2026, 8, 11, 12, 0, 0, tzinfo=UTC)
_RECEIVED = _AT + timedelta(milliseconds=40)


def _snapshot(pid: str = "live-1", *, state: str = "open", closed: bool = False) -> LiveSnapshot:
    return LiveSnapshot(
        position_id=pid,
        symbol="ACEUSDT",
        long_exchange="aster",
        short_exchange="binance",
        state=state,
        opened_at=_AT - timedelta(seconds=5),
        created_at=_AT,
        closed_at=_AT if closed else None,
        long_leg_quantity=Decimal(3),
        long_leg_price=Decimal(101),
        short_leg_quantity=Decimal(-3),
        short_leg_price=Decimal(99),
        long_exit_price=Decimal(100) if closed else None,
        short_exit_price=Decimal(100) if closed else None,
        close_reason="basis_diverged" if closed else None,
        funding_received_usd=Decimal("1.0"),
        fees_paid_usd=Decimal("0.2"),
    )


class _FakeFeed:
    def __init__(self, rows: dict[str, LiveSnapshot], open_ids: list[str] | None = None) -> None:
        self.rows = rows
        self._open_ids = open_ids

    async def read(self, position_id: str) -> LiveSnapshot | None:
        return self.rows.get(position_id)

    async def open_ids(self) -> list[str]:
        if self._open_ids is not None:
            return self._open_ids
        return [pid for pid, s in self.rows.items() if s.state == "open"]


class _FakeExecution:
    """Scripted MirroredExecution: records calls, plays back results."""

    def __init__(self, *, existing_open: set[str] | None = None, unquotable: str | None = None) -> None:
        self.existing_open = set(existing_open or set())
        self.unquotable = unquotable
        self.opened: list[LiveMirrorIdentity] = []
        self.closed: list[tuple[str, str]] = []

    async def open_mirrored(self, identity: LiveMirrorIdentity) -> MirrorOpened | Unquotable:
        if self.unquotable is not None:
            return Unquotable(venue=self.unquotable)
        already = identity.position_id in self.existing_open
        self.opened.append(identity)
        self.existing_open.add(identity.position_id)
        return MirrorOpened(
            position_id=identity.position_id,
            long_fill_price=Decimal(100),
            short_fill_price=Decimal(100),
            entry_fees_usd=Decimal("0.1"),
            opened_at=_RECEIVED,
            already_existed=already,
        )

    async def close_mirrored(self, position_id: str, live_reason: str) -> MirrorClosed | Unquotable | None:
        if position_id not in self.existing_open:
            return None
        self.closed.append((position_id, live_reason))
        self.existing_open.discard(position_id)
        return MirrorClosed(
            position_id=position_id,
            long_exit_price=Decimal(100),
            short_exit_price=Decimal(100),
            funding_received_usd=Decimal("0.9"),
            fees_paid_usd=Decimal("0.2"),
            realized_pnl_usd=Decimal("0.7"),
            closed_at=_RECEIVED,
        )

    async def open_mirror_ids(self) -> list[str]:
        return sorted(self.existing_open)


class _FakeRecorder:
    def __init__(self) -> None:
        self.opens: list[tuple[str, bool, Decimal | None]] = []  # (pid, late, notify)
        self.closes: list[tuple[str, bool]] = []  # (pid, late)
        self.skipped: list[str] = []
        self.unquotable: list[tuple[str, str]] = []

    async def record_open(self, live, mirror) -> None:
        self.opens.append((live.position_id, mirror.late, mirror.delta_notify_sec))

    async def record_close(self, live, mirror) -> None:
        self.closes.append((live.position_id, mirror.late))

    async def record_skipped(self, live) -> None:
        self.skipped.append(live.position_id)

    async def record_unquotable(self, live, venue) -> None:
        self.unquotable.append((live.position_id, venue))


def _lifecycle(feed: _FakeFeed, execution: _FakeExecution, recorder: _FakeRecorder) -> MirrorLifecycle:
    return MirrorLifecycle(feed=feed, execution=execution, recorder=recorder)


def _event(pid: str = "live-1", kind: str = "opened") -> MirrorEvent:
    return MirrorEvent(position_id=pid, event=kind, at=_AT, received_at=_RECEIVED)


# Unit


async def test_opened_event_opens_mirror_with_live_identity() -> None:
    execution = _FakeExecution()
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot()}), execution, recorder)

    await lc.handle_event(_event())

    (identity,) = execution.opened
    # Exact quantities and venues from the live row; no sizing exists here.
    assert (identity.long_quantity, identity.short_quantity) == (Decimal(3), Decimal(3))
    assert (identity.long_exchange.name, identity.short_exchange.name) == ("aster", "binance")
    ((pid, late, notify),) = recorder.opens
    assert (pid, late) == ("live-1", False)
    assert notify == Decimal("0.04")  # received_at - at, its own axis


async def test_closed_event_closes_with_live_reason() -> None:
    execution = _FakeExecution(existing_open={"live-1"})
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot(state="closed", closed=True)}), execution, recorder)

    await lc.handle_event(_event(kind="closed"))

    assert execution.closed == [("live-1", "basis_diverged")]
    assert recorder.closes == [("live-1", False)]


async def test_failed_event_records_counterfactual_and_opens_nothing() -> None:
    execution = _FakeExecution()
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot(state="failed")}), execution, recorder)

    await lc.handle_event(_event(kind="failed"))

    assert recorder.skipped == ["live-1"]
    assert execution.opened == []


async def test_duplicate_opened_is_noop() -> None:
    execution = _FakeExecution(existing_open={"live-1"})
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot()}), execution, recorder)

    await lc.handle_event(_event())

    assert recorder.opens == []  # already_existed swallows the duplicate doorbell


async def test_closed_before_opened_reconciles_the_row() -> None:
    """Only the second doorbell arrived: the mirror opens LATE and closes immediately - the full trail
    exists, slippage axes stay clean.
    """
    execution = _FakeExecution()
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot(state="closed", closed=True)}), execution, recorder)

    await lc.handle_event(_event(kind="closed"))

    assert len(execution.opened) == 1
    assert execution.closed == [("live-1", "basis_diverged")]
    assert recorder.opens[0][1] is True  # late open
    assert recorder.closes == [("live-1", True)]  # late close


async def test_unquotable_leg_is_recorded_not_raised() -> None:
    execution = _FakeExecution(unquotable="hyperliquid")
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot()}), execution, recorder)

    await lc.handle_event(_event())

    assert recorder.unquotable == [("live-1", "hyperliquid")]
    assert recorder.opens == []


async def test_vanished_live_row_is_logged_not_fatal() -> None:
    execution = _FakeExecution()
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({}), execution, recorder)

    await lc.handle_event(_event(pid="ghost"))  # no raise

    assert execution.opened == [] and recorder.opens == []


async def test_unknown_event_kind_is_logged_not_fatal() -> None:
    execution = _FakeExecution()
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot()}), execution, recorder)

    await lc.handle_event(_event(kind="intent"))  # v2 word; today just logged

    assert execution.opened == [] and recorder.opens == []


async def test_incomplete_identity_is_logged_not_fatal() -> None:
    from dataclasses import replace

    execution = _FakeExecution()
    recorder = _FakeRecorder()
    legless = replace(_snapshot(), long_leg_quantity=None)
    lc = _lifecycle(_FakeFeed({"live-1": legless}), execution, recorder)

    await lc.handle_event(_event())

    assert execution.opened == [] and recorder.opens == []


# Boundary - reconcile


async def test_startup_reconcile_opens_missing_mirrors_as_late() -> None:
    execution = _FakeExecution()
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot("live-1"), "live-2": _snapshot("live-2")}), execution, recorder)

    await lc.reconcile()

    assert {i.position_id for i in execution.opened} == {"live-1", "live-2"}
    assert all(late for _, late, _ in recorder.opens)


async def test_startup_reconcile_closes_orphaned_mirrors() -> None:
    execution = _FakeExecution(existing_open={"gone-live"})
    recorder = _FakeRecorder()
    feed = _FakeFeed({"gone-live": _snapshot("gone-live", state="closed", closed=True)}, open_ids=[])
    lc = _lifecycle(feed, execution, recorder)

    await lc.reconcile()

    assert execution.closed == [("gone-live", "basis_diverged")]
    assert recorder.closes == [("gone-live", True)]


async def test_reconcile_orphan_with_vanished_row_closes_but_records_nothing() -> None:
    """The live row is gone entirely: the mirror stops accruing, but no comparison half is fabricated -
    absence is the record.
    """
    execution = _FakeExecution(existing_open={"vanished"})
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({}, open_ids=[]), execution, recorder)

    await lc.reconcile()

    assert execution.closed == [("vanished", "manual")]
    assert recorder.closes == []


async def test_reconcile_is_idempotent_over_live_mirrors() -> None:
    execution = _FakeExecution(existing_open={"live-1"})
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot()}), execution, recorder)

    await lc.reconcile()

    assert recorder.opens == []  # already mirrored: nothing re-recorded
    assert execution.closed == []


async def test_reconcile_skips_open_id_whose_row_vanished_mid_sweep() -> None:
    execution = _FakeExecution()
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({}, open_ids=["flicker"]), execution, recorder)

    await lc.reconcile()

    assert execution.opened == [] and recorder.opens == []


async def test_closed_before_opened_with_unquotable_open_records_the_fact_only() -> None:
    execution = _FakeExecution(unquotable="aster")
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot(state="closed", closed=True)}), execution, recorder)

    await lc.handle_event(_event(kind="closed"))

    assert recorder.unquotable == [("live-1", "aster")]
    assert recorder.closes == []  # nothing to close; the fact is the record


async def test_unquotable_close_is_recorded_and_mirror_left_open() -> None:
    class _CloseBlind(_FakeExecution):
        async def close_mirrored(self, position_id: str, live_reason: str):
            return Unquotable(venue="binance")

    execution = _CloseBlind(existing_open={"live-1"})
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot(state="closed", closed=True)}), execution, recorder)

    await lc.handle_event(_event(kind="closed"))

    assert recorder.unquotable == [("live-1", "binance")]
    assert recorder.closes == []


async def test_missing_payload_timestamp_means_unmeasured_notify() -> None:
    execution = _FakeExecution()
    recorder = _FakeRecorder()
    lc = _lifecycle(_FakeFeed({"live-1": _snapshot()}), execution, recorder)

    await lc.handle_event(MirrorEvent(position_id="live-1", event="opened", at=None, received_at=_RECEIVED))

    ((_, _, notify),) = recorder.opens
    assert notify is None  # absence, not a fabricated zero
