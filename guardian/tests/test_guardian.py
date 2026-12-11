"""The poll end to end with fakes: fencing, escalation, halt, notify, flatten."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from guardian.application.guardian import ExposureGuardian
from guardian.application.ports import FlattenResult
from guardian.application.settings import GuardianSettings
from guardian.domain.churn import OpenLegFill
from guardian.domain.exposure import BookLeg, BookRead, FindingKind, VenueLeg, VenueRead
from guardian.domain.flatten import FlattenOrder


T0 = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


class _Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def tick(self, seconds: int = 60) -> None:
        self.now += timedelta(seconds=seconds)


@dataclass
class _Source:
    answers: dict[str, object] = field(default_factory=dict)  # VenueRead | Exception | "hang"

    async def read(self, venue: str) -> VenueRead:
        answer = self.answers.get(venue, VenueRead(venue))
        if isinstance(answer, Exception):
            raise answer
        if answer == "hang":
            await asyncio.sleep(10)
        return answer  # type: ignore[return-value]


@dataclass
class _Book:
    legs: tuple[BookLeg, ...] = ()
    fills: tuple[OpenLegFill, ...] = ()
    fail: Exception | None = None
    fail_fills: Exception | None = None
    not_ok: bool = False

    async def open_legs(self) -> BookRead:
        if self.fail:
            raise self.fail
        if self.not_ok:
            return BookRead(ok=False, error="pool exhausted")
        return BookRead(legs=self.legs)

    async def open_leg_fills(self, *, since: datetime) -> tuple[OpenLegFill, ...]:
        if self.fail_fills:
            raise self.fail_fills
        return self.fills


@dataclass
class _Notifier:
    sent: list[tuple[str, str]] = field(default_factory=list)

    async def send(self, *, severity: str, message: str) -> None:
        self.sent.append((severity, message))


@dataclass
class _Halt:
    reason: str | None = None
    ours: bool = False

    def ensure(self, reason: str) -> bool:
        changed = self.reason is None
        self.reason, self.ours = reason, True
        return changed

    def release(self) -> bool:
        if not self.ours:
            return False
        self.reason, self.ours = None, False
        return True

    def owned(self) -> bool:
        return self.ours


@dataclass
class _Flattener:
    result: FlattenResult | Exception = field(default_factory=lambda: FlattenResult("filled", Decimal("4.53")))
    orders: list[FlattenOrder] = field(default_factory=list)

    async def flatten(self, order: FlattenOrder) -> FlattenResult:
        self.orders.append(order)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _leg(venue: str, symbol: str, qty: str, price: str = "1") -> VenueLeg:
    return VenueLeg(venue=venue, symbol=symbol, qty=Decimal(qty), mark_price=Decimal(price))


def _settings(**over: object) -> GuardianSettings:
    base: dict[str, object] = {
        "venues": ("aster", "binance"),
        "venue_timeout_sec": 0.05,
        "escalate_after_polls": 2,
        "halt_after_polls": 1,
        "blind_halt_after_polls": 2,
        "remind_every_polls": 0,
        "flatten_after_polls": 2,
    }
    base.update(over)
    return GuardianSettings(**base)  # type: ignore[arg-type]


def _guardian(settings: GuardianSettings | None = None, **parts: object) -> tuple[ExposureGuardian, dict[str, object]]:
    deps: dict[str, object] = {
        "source": _Source(),
        "book": _Book(),
        "notifier": _Notifier(),
        "halt": _Halt(),
        "clock": _Clock(),
        "flattener": None,
    }
    deps.update(parts)
    guardian = ExposureGuardian(settings=settings or _settings(), **deps)  # type: ignore[arg-type]
    return guardian, deps


async def test_clean_poll_is_silent_and_unhalted() -> None:
    source = _Source(
        {
            "aster": VenueRead("aster", (_leg("aster", "X", "100"),)),
            "binance": VenueRead("binance", (_leg("binance", "X", "-100"),)),
        }
    )
    book = _Book(legs=(BookLeg("p", "aster", "X", Decimal(100)), BookLeg("p", "binance", "X", Decimal(-100))))
    guardian, deps = _guardian(source=source, book=book)
    report = await guardian.poll()
    assert report.findings == () and report.events == ()
    assert report.halted is False and report.halt_changed is False
    assert deps["notifier"].sent == []  # type: ignore[attr-defined]
    assert report.all_venues_read and report.exposure == () and report.blind == ()


async def test_venue_exception_timeout_and_wrong_answer_are_fenced() -> None:
    source = _Source({"aster": ConnectionError("refused"), "binance": "hang"})
    guardian, _ = _guardian(_settings(venues=("aster", "binance", "okx")), source=source)
    guardian._source.answers["okx"] = VenueRead("bybit")  # type: ignore[attr-defined]
    report = await guardian.poll()
    errors = {r.venue: r.error for r in report.reads}
    assert errors["aster"] == "ConnectionError: refused"
    assert errors["binance"] == "timeout after 0.05s"
    assert errors["okx"] == "source answered for 'bybit'"
    assert {f.kind for f in report.findings} == {FindingKind.VENUE_UNREADABLE}
    assert not report.all_venues_read


async def test_book_failure_keeps_the_venue_diff_running() -> None:
    source = _Source({"aster": VenueRead("aster", (_leg("aster", "X", "100"),))})
    guardian, deps = _guardian(source=source, book=_Book(fail=RuntimeError("connection refused")))
    report = await guardian.poll()
    assert [f.kind for f in report.findings] == [FindingKind.BOOK_UNAVAILABLE, FindingKind.NAKED]
    assert report.book.error == "RuntimeError: connection refused"
    assert report.halted is True  # naked halts even with the DB down
    assert deps["halt"].reason.startswith("guardian: naked")  # type: ignore[attr-defined]


async def test_book_not_ok_is_reported_as_is() -> None:
    guardian, _ = _guardian(book=_Book(not_ok=True))
    report = await guardian.poll()
    assert report.book.error == "pool exhausted" and report.findings[0].kind is FindingKind.BOOK_UNAVAILABLE


async def test_churn_query_failure_is_an_error_not_a_crash() -> None:
    guardian, _ = _guardian(book=_Book(fail_fills=TimeoutError("slow")))
    report = await guardian.poll()
    assert report.errors == ("churn query failed: TimeoutError: slow",)
    assert report.findings == ()


async def test_churn_from_fills_halts_and_notifies() -> None:
    fills = tuple(OpenLegFill("ZBTUSDT", f"p{i}", T0 - timedelta(minutes=i * 3)) for i in range(3))
    guardian, deps = _guardian(book=_Book(fills=fills))
    report = await guardian.poll()
    assert report.findings[0].kind is FindingKind.CHURN and report.halted
    sent = deps["notifier"].sent  # type: ignore[attr-defined]
    assert sent[0][0] == "warning" and "CHURN ZBTUSDT" in sent[0][1]
    assert sent[1][0] == "error" and sent[1][1].startswith("GUARDIAN halted entries")


async def test_escalation_halt_release_cycle() -> None:
    aster = VenueRead("aster", (_leg("aster", "MRVLUSDT", "4.53", "219.7"),))
    source = _Source({"aster": aster})
    guardian, deps = _guardian(source=source)
    clock: _Clock = deps["clock"]  # type: ignore[assignment]
    notifier: _Notifier = deps["notifier"]  # type: ignore[assignment]
    halt: _Halt = deps["halt"]  # type: ignore[assignment]

    first = await guardian.poll()
    assert first.halted and first.halt_changed
    assert [s for s, _ in notifier.sent] == ["warning", "error", "error"]  # untracked, naked, halt
    assert "naked" in (halt.reason or "") and "(+1 more)" in (halt.reason or "")

    clock.tick()
    second = await guardian.poll()
    assert second.halted and not second.halt_changed
    confirmed = [m for s, m in notifier.sent if "CONFIRMED x2" in m]
    assert len(confirmed) == 2

    clock.tick()
    source.answers["aster"] = VenueRead("aster")
    third = await guardian.poll()
    assert not third.halted and third.halt_changed and halt.reason is None
    assert notifier.sent[-1] == ("info", "GUARDIAN released its halt - no open findings")
    cleared = [m for s, m in notifier.sent if "cleared after 2 poll" in m]
    assert len(cleared) == 2


async def test_operator_halt_is_not_released() -> None:
    guardian, deps = _guardian(halt=_Halt(reason="manual", ours=False))
    report = await guardian.poll()
    assert not report.halted and not report.halt_changed
    assert deps["halt"].reason == "manual"  # type: ignore[attr-defined]


async def test_blindness_halts_after_n_polls() -> None:
    source = _Source({"aster": ConnectionError("dns")})
    guardian, deps = _guardian(source=source, book=_Book(fail=RuntimeError("db down")))
    clock: _Clock = deps["clock"]  # type: ignore[assignment]
    first = await guardian.poll()
    assert not first.halted
    clock.tick()
    second = await guardian.poll()
    assert second.halted
    assert deps["halt"].reason == "guardian: guardian blind for 2 polls: aster, db"  # type: ignore[attr-defined]


async def test_halt_after_polls_delays_the_halt() -> None:
    source = _Source({"aster": VenueRead("aster", (_leg("aster", "X", "100"),))})
    guardian, deps = _guardian(_settings(halt_after_polls=2), source=source)
    assert not (await guardian.poll()).halted
    deps["clock"].tick()  # type: ignore[attr-defined]
    assert (await guardian.poll()).halted


async def test_reminder_is_sent_when_configured() -> None:
    source = _Source({"aster": VenueRead("aster", (_leg("aster", "X", "100"),))})
    guardian, deps = _guardian(_settings(remind_every_polls=1), source=source)
    for _ in range(4):
        await guardian.poll()
        deps["clock"].tick()  # type: ignore[attr-defined]
    assert any("still open" in m for _, m in deps["notifier"].sent)  # type: ignore[attr-defined]


class TestFlatten:
    def _naked(self) -> _Source:
        return _Source({"aster": VenueRead("aster", (_leg("aster", "MRVLUSDT", "4.53", "219.7"),))})

    async def test_disarmed_never_calls_the_flattener(self) -> None:
        flattener = _Flattener()
        guardian, deps = _guardian(_settings(flatten_enabled=False), source=self._naked(), flattener=flattener)
        for _ in range(3):
            report = await guardian.poll()
            deps["clock"].tick()  # type: ignore[attr-defined]
        assert flattener.orders == [] and report.flatten == ()

    async def test_armed_flattens_after_confirmation_and_never_assumes_a_fill(self) -> None:
        flattener = _Flattener()
        guardian, deps = _guardian(_settings(flatten_enabled=True), source=self._naked(), flattener=flattener)
        first = await guardian.poll()
        assert first.flatten == () and flattener.orders == []
        deps["clock"].tick()  # type: ignore[attr-defined]
        second = await guardian.poll()
        (attempt,) = second.flatten
        assert attempt.order.venue == "aster" and attempt.order.side == "sell" and attempt.order.qty == Decimal("4.53")
        assert attempt.result is not None and attempt.result.status == "filled"
        assert any(m.startswith("GUARDIAN flatten SELL 4.53 MRVLUSDT on aster") for _, m in deps["notifier"].sent)  # type: ignore[attr-defined]
        # The venue still shows the leg next poll: the governor refuses, no second order.
        deps["clock"].tick()  # type: ignore[attr-defined]
        third = await guardian.poll()
        (refused,) = third.flatten
        assert refused.result is None and refused.refusal is not None and "cooldown" in refused.refusal
        assert len(flattener.orders) == 1

    async def test_flattener_exception_is_reported_as_failed(self) -> None:
        flattener = _Flattener(result=RuntimeError("venue 500"))
        guardian, _ = _guardian(
            _settings(flatten_enabled=True, flatten_after_polls=1), source=self._naked(), flattener=flattener
        )
        report = await guardian.poll()
        (attempt,) = report.flatten
        assert attempt.result is not None and attempt.result.status == "failed"
        assert attempt.result.error == "RuntimeError: venue 500"

    async def test_no_plan_when_nothing_holds_the_side(self) -> None:
        # Naked judged from the DB side: the venue read is fine but shows a
        # short while the book expects a long - plan needs a same-sign leg.
        source = _Source(
            {
                "aster": VenueRead("aster", (_leg("aster", "X", "-10", "2"),)),
                "binance": VenueRead("binance", (_leg("binance", "X", "-10", "2"),)),
            }
        )
        flattener = _Flattener()
        guardian, _ = _guardian(
            _settings(flatten_enabled=True, flatten_after_polls=1, flatten_max_notional_usd=Decimal("1")),
            source=source,
            flattener=flattener,
        )
        report = await guardian.poll()
        assert report.flatten == () and flattener.orders == []

    async def test_armed_without_a_flattener_is_a_noop(self) -> None:
        guardian, _ = _guardian(
            _settings(flatten_enabled=True, flatten_after_polls=1), source=self._naked(), flattener=None
        )
        assert (await guardian.poll()).flatten == ()


def test_escalator_is_exposed() -> None:
    guardian, _ = _guardian()
    assert guardian.escalator.escalate_after == 2


@pytest.mark.parametrize("kind", [FindingKind.NAKED, FindingKind.LEG_MISSING])
async def test_halt_reason_prefers_naked(kind: FindingKind) -> None:
    # Untracked + naked on one symbol: the naked finding names the halt.
    source = _Source({"aster": VenueRead("aster", (_leg("aster", "X", "100"),))})
    book = _Book(legs=(BookLeg("p", "binance", "X", Decimal(-100)),)) if kind is FindingKind.LEG_MISSING else _Book()
    guardian, deps = _guardian(source=source, book=book)
    await guardian.poll()
    assert deps["halt"].reason.startswith("guardian: naked")  # type: ignore[attr-defined]
