"""ExposureGuardian - one poll: read every venue, read the book, diff, escalate, halt, notify, and
(only when armed) flatten.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

import structlog

from guardian.application import messages
from guardian.application.ports import (
    BookReader,
    Clock,
    Flattener,
    FlattenResult,
    HaltSwitch,
    Notifier,
    PositionSource,
)
from guardian.application.settings import GuardianSettings
from guardian.domain.churn import OpenLegFill, detect_churn
from guardian.domain.escalation import Escalator, Event, Sighting
from guardian.domain.exposure import BookRead, Finding, FindingKind, Tolerance, VenueRead, diff_exposure
from guardian.domain.flatten import FlattenGovernor, FlattenOrder, plan_flatten


_log = structlog.get_logger("guardian")


@dataclass(frozen=True, slots=True)
class FlattenAttempt:
    order: FlattenOrder
    result: FlattenResult | None
    refusal: str | None = None


@dataclass(frozen=True, slots=True)
class PollReport:
    reads: tuple[VenueRead, ...]
    book: BookRead
    findings: tuple[Finding, ...]
    events: tuple[Event, ...]
    halted: bool
    halt_changed: bool
    flatten: tuple[FlattenAttempt, ...] = ()
    errors: tuple[str, ...] = field(default=())

    @property
    def exposure(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.is_exposure)

    @property
    def blind(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.is_blind)

    @property
    def all_venues_read(self) -> bool:
        return all(r.ok for r in self.reads)


class ExposureGuardian:
    def __init__(
        self,
        *,
        settings: GuardianSettings,
        source: PositionSource,
        book: BookReader,
        notifier: Notifier,
        halt: HaltSwitch,
        clock: Clock,
        flattener: Flattener | None = None,
        escalator: Escalator | None = None,
        governor: FlattenGovernor | None = None,
    ) -> None:
        self._settings = settings
        self._source = source
        self._book = book
        self._notifier = notifier
        self._halt = halt
        self._clock = clock
        self._flattener = flattener
        self._escalator = escalator or Escalator(
            escalate_after=settings.escalate_after_polls,
            remind_every=settings.remind_every_polls,
        )
        self._governor = governor or FlattenGovernor(
            cooldown=timedelta(seconds=settings.flatten_cooldown_sec),
            max_per_symbol_per_hour=settings.flatten_max_actions_per_symbol_per_hour,
        )
        self._tolerance = Tolerance(rel=settings.qty_rel_tolerance, abs_usd=settings.abs_usd_tolerance)

    @property
    def escalator(self) -> Escalator:
        return self._escalator

    # reads

    async def _read_venue(self, venue: str) -> VenueRead:
        try:
            read = await asyncio.wait_for(self._source.read(venue), timeout=self._settings.venue_timeout_sec)
        except TimeoutError:
            return VenueRead(venue=venue, ok=False, error=f"timeout after {self._settings.venue_timeout_sec:g}s")
        except Exception as exc:
            return VenueRead(venue=venue, ok=False, error=f"{type(exc).__name__}: {exc}"[:200])
        if read.venue != venue:
            return VenueRead(venue=venue, ok=False, error=f"source answered for {read.venue!r}")
        return read

    async def _read_book(self) -> tuple[BookRead, tuple[OpenLegFill, ...], str | None]:
        try:
            book = await self._book.open_legs()
        except Exception as exc:
            return BookRead(ok=False, error=f"{type(exc).__name__}: {exc}"[:200]), (), None
        if not book.ok:
            return book, (), None
        since = self._clock() - timedelta(minutes=self._settings.churn_window_min)
        try:
            fills = await self._book.open_leg_fills(since=since)
        except Exception as exc:
            # The exposure diff can still run on the book we have; say so.
            return book, (), f"churn query failed: {type(exc).__name__}: {exc}"[:200]
        return book, fills, None

    # policy

    def _halt_reason(self) -> str | None:
        exposure = [s for s in self._escalator.at_least(self._settings.halt_after_polls) if s.finding.is_exposure]
        if exposure:
            worst = sorted(exposure, key=lambda s: (s.finding.kind is not FindingKind.NAKED, s.finding.key))[0]
            more = f" (+{len(exposure) - 1} more)" if len(exposure) > 1 else ""
            return f"{worst.finding.kind.value} {worst.finding.venue or ''} {worst.finding.symbol or ''}: {worst.finding.detail}{more}".replace(
                "  ", " "
            )
        blind = [s for s in self._escalator.at_least(self._settings.blind_halt_after_polls) if s.finding.is_blind]
        if blind:
            names = ", ".join(sorted(s.finding.venue or "db" for s in blind))
            return f"guardian blind for {blind[0].count} polls: {names}"
        return None

    async def _apply_halt(self) -> tuple[bool, bool]:
        reason = self._halt_reason()
        if reason is not None:
            changed = self._halt.ensure(f"guardian: {reason}")
            if changed:
                _log.error("guardian_halt_written", reason=reason)
                await self._notifier.send(severity="error", message=messages.format_halt(reason))
            return True, changed
        changed = self._halt.release()
        if changed:
            _log.warning("guardian_halt_released")
            await self._notifier.send(severity="info", message=messages.format_release())
        return False, changed

    async def _notify(self, events: list[Event]) -> None:
        for event in events:
            log = _log.info if event.transition.value == "cleared" else _log.warning
            log(
                f"guardian_finding_{event.transition.value}",
                kind=event.finding.kind.value,
                venue=event.finding.venue,
                symbol=event.finding.symbol,
                count=event.count,
                expected=None if event.finding.expected is None else str(event.finding.expected),
                actual=None if event.finding.actual is None else str(event.finding.actual),
                notional_usd=None if event.finding.notional_usd is None else str(event.finding.notional_usd),
                detail=event.finding.detail,
            )
            await self._notifier.send(severity=messages.severity_for(event), message=messages.format_event(event))

    async def _maybe_flatten(self, reads: tuple[VenueRead, ...]) -> tuple[FlattenAttempt, ...]:
        if not self._settings.flatten_enabled or self._flattener is None:
            return ()
        now = self._clock()
        attempts: list[FlattenAttempt] = []
        naked: list[Sighting] = [
            s
            for s in self._escalator.at_least(self._settings.flatten_after_polls)
            if s.finding.kind is FindingKind.NAKED
        ]
        for sighting in naked:
            finding = sighting.finding
            decision = plan_flatten(
                symbol=finding.symbol or "",
                net=finding.actual or Decimal(0),
                reads=reads,
                max_notional_usd=self._settings.flatten_max_notional_usd,
            )
            if decision.order is None:
                _log.warning("guardian_flatten_not_planned", symbol=finding.symbol, reason=decision.reason)
                continue
            order = decision.order
            refusal = self._governor.refusal(order, now)
            if refusal is not None:
                _log.warning("guardian_flatten_refused", venue=order.venue, symbol=order.symbol, reason=refusal)
                attempts.append(FlattenAttempt(order=order, result=None, refusal=refusal))
                continue
            # Recorded before the send: an exception after the venue accepted
            # the order must still count against the cooldown.
            self._governor.record(order, now)
            try:
                result = await self._flattener.flatten(order)
            except Exception as exc:
                result = FlattenResult(
                    status="failed", filled_qty=Decimal(0), error=f"{type(exc).__name__}: {exc}"[:200]
                )
            outcome = f"{result.status}, filled {result.filled_qty:f}" + (f": {result.error}" if result.error else "")
            _log.error(
                "guardian_flatten_sent",
                venue=order.venue,
                symbol=order.symbol,
                side=order.side,
                qty=str(order.qty),
                status=result.status,
                filled=str(result.filled_qty),
                error=result.error,
            )
            await self._notifier.send(severity="error", message=messages.format_flatten(order, outcome))
            attempts.append(FlattenAttempt(order=order, result=result))
        return tuple(attempts)

    # the poll

    async def poll(self) -> PollReport:
        now = self._clock()
        reads = tuple(await asyncio.gather(*(self._read_venue(v) for v in self._settings.venues)))
        book, fills, book_error = await self._read_book()
        errors: list[str] = [] if book_error is None else [book_error]

        findings = diff_exposure(reads, book, self._tolerance)
        findings.extend(
            detect_churn(
                fills,
                now=now,
                window=timedelta(minutes=self._settings.churn_window_min),
                threshold=self._settings.churn_threshold,
            )
        )
        events = self._escalator.observe(findings, now)
        await self._notify(events)
        halted, halt_changed = await self._apply_halt()
        flatten = await self._maybe_flatten(reads)

        _log.info(
            "guardian_poll",
            venues=len(reads),
            venues_ok=sum(1 for r in reads if r.ok),
            book_ok=book.ok,
            open_legs=len(book.legs),
            venue_legs=sum(len(r.legs) for r in reads if r.ok),
            findings=len(findings),
            exposure=sum(1 for f in findings if f.is_exposure),
            halted=halted,
            errors=errors,
        )
        return PollReport(
            reads=reads,
            book=book,
            findings=tuple(findings),
            events=tuple(events),
            halted=halted,
            halt_changed=halt_changed,
            flatten=flatten,
            errors=tuple(errors),
        )
