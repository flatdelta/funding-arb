"""mirror-lifecycle - follow live without a single decision of our own."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import structlog

from bot.application.ports.comparison_recorder import (
    ComparisonRecorder,
    LiveSnapshot,
    MirrorCloseFacts,
    MirrorOpenFacts,
)
from bot.application.ports.live_feed import LiveFeedReader
from bot.application.ports.mirrored_execution import (
    LiveMirrorIdentity,
    MirroredExecution,
    Unquotable,
)
from bot.domain.value_objects.symbol import Exchange, Symbol


_log = structlog.get_logger("bot.shadow.lifecycle")


@dataclass(frozen=True, slots=True)
class MirrorEvent:
    """One parsed doorbell, as the presentation loop hands it over."""

    position_id: str
    event: str  # opened | closed | failed
    at: datetime | None
    received_at: datetime


class MirrorLifecycle:
    def __init__(
        self,
        *,
        feed: LiveFeedReader,
        execution: MirroredExecution,
        recorder: ComparisonRecorder,
    ) -> None:
        self._feed = feed
        self._execution = execution
        self._recorder = recorder

    # events

    async def handle_event(self, event: MirrorEvent) -> None:
        snapshot = await self._feed.read(event.position_id)
        if snapshot is None:
            # The doorbell names a row the view does not know: log and live on
            # - the reconcile sweep is the safety net.
            _log.warning("mirror_event_row_vanished", position_id=event.position_id, kind=event.event)
            return
        notify_sec = _notify_sec(event)

        if event.event == "opened":
            await self._open(snapshot, late=False, notify_sec=notify_sec)
        elif event.event == "closed":
            await self._close(snapshot, notify_sec=notify_sec)
        elif event.event == "failed":
            await self._recorder.record_skipped(snapshot)
        else:
            _log.warning("mirror_event_unknown", kind=event.event, position_id=event.position_id)

    # reconcile

    async def reconcile(self) -> None:
        """Startup / post-reconnect sweep: whatever the doorbell missed."""
        live_open = set(await self._feed.open_ids())

        for position_id in sorted(live_open):
            snapshot = await self._feed.read(position_id)
            if snapshot is not None:
                await self._open(snapshot, late=True, notify_sec=None)

        for mirror_id in await self._execution.open_mirror_ids():
            if mirror_id in live_open:
                continue
            snapshot = await self._feed.read(mirror_id)
            if snapshot is None:
                # Live row gone entirely: close the mirror so it stops
                # accruing, but record NOTHING - a fabricated snapshot would
                # overwrite real copied numbers with blanks.
                _log.warning("mirror_orphan_live_row_vanished", position_id=mirror_id)
                await self._execution.close_mirrored(mirror_id, "manual")
                continue
            await self._close(snapshot, late=True)

    # internals

    async def _open(self, snapshot: LiveSnapshot, *, late: bool, notify_sec: Decimal | None) -> None:
        identity = _identity(snapshot)
        if identity is None:
            _log.warning("mirror_open_identity_incomplete", position_id=snapshot.position_id)
            return
        result = await self._execution.open_mirrored(identity)
        if isinstance(result, Unquotable):
            await self._recorder.record_unquotable(snapshot, result.venue)
            return
        if result.already_existed:
            return  # duplicate doorbell / reconcile over a live mirror
        await self._recorder.record_open(
            snapshot,
            MirrorOpenFacts(
                opened_at=result.opened_at,
                sim_long_entry=result.long_fill_price,
                sim_short_entry=result.short_fill_price,
                late=late,
                delta_notify_sec=notify_sec,
            ),
        )

    async def _close(self, snapshot: LiveSnapshot, *, late: bool = False, notify_sec: Decimal | None = None) -> None:
        reason = snapshot.close_reason or "manual"
        result = await self._execution.close_mirrored(snapshot.position_id, reason)
        if result is None:
            # closed arrived before opened: mirror the full story late - open
            # at current quotes, then close, both out of the slippage axes.
            _log.info("mirror_closed_before_opened", position_id=snapshot.position_id)
            await self._open(snapshot, late=True, notify_sec=None)
            result = await self._execution.close_mirrored(snapshot.position_id, reason)
            if result is None:
                # identity was incomplete or the open was unquotable - already
                # recorded by _open; nothing to close.
                return
            late = True
        if isinstance(result, Unquotable):
            await self._recorder.record_unquotable(snapshot, result.venue)
            return
        await self._recorder.record_close(
            snapshot,
            MirrorCloseFacts(
                closed_at=result.closed_at,
                sim_long_exit=result.long_exit_price,
                sim_short_exit=result.short_exit_price,
                sim_funding_usd=result.funding_received_usd,
                sim_fees_usd=result.fees_paid_usd,
                sim_realized_usd=result.realized_pnl_usd,
                late=late,
                delta_notify_sec=notify_sec,
            ),
        )


def _notify_sec(event: MirrorEvent) -> Decimal | None:
    if event.at is None:
        return None
    return Decimal(str((event.received_at - event.at).total_seconds()))


def _identity(snapshot: LiveSnapshot) -> LiveMirrorIdentity | None:
    if snapshot.long_leg_quantity is None or snapshot.short_leg_quantity is None:
        return None
    return LiveMirrorIdentity(
        position_id=snapshot.position_id,
        symbol=Symbol(snapshot.symbol),
        long_exchange=Exchange(snapshot.long_exchange),
        short_exchange=Exchange(snapshot.short_exchange),
        long_quantity=abs(snapshot.long_leg_quantity),
        short_quantity=abs(snapshot.short_leg_quantity),
    )
