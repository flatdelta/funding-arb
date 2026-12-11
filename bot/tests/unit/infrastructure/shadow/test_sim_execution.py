"""sim-execution (shadow-bot module 2): the mirror executes, never decides."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from decimal import Decimal

from bot.application.ports.executor import LegExecutionResult
from bot.application.ports.mirrored_execution import (
    LiveMirrorIdentity,
    MirrorClosed,
    MirroredExecution,
    MirrorOpened,
    Unquotable,
)
from bot.application.services.maker_execution_policy import FillEvent, LegSpec, MakerConfig
from bot.domain.entities.position_types import ExitReason, PositionId
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.shadow import sim_execution as mod
from bot.infrastructure.shadow.sim_execution import SimMirrorExecution
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)


_NOW = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)


class _FakeExecutor:
    """Deterministic ExecutorPort: one taker fill per leg at a per-venue price with a per-venue fee;
    venues in ``blind`` fail with no fills.
    """

    def __init__(
        self,
        prices: dict[str, Decimal],
        fees: dict[str, Decimal] | None = None,
        blind: frozenset[str] = frozenset(),
    ) -> None:
        self.prices = prices
        self.fees = fees or {}
        self.blind = blind

    async def execute_leg(self, spec: LegSpec, config: MakerConfig) -> LegExecutionResult:
        return self._result(spec)

    async def execute_paired(
        self,
        long_spec: LegSpec,
        short_spec: LegSpec,
        config: MakerConfig,
    ) -> tuple[LegExecutionResult, LegExecutionResult]:
        return self._result(long_spec), self._result(short_spec)

    def _result(self, spec: LegSpec) -> LegExecutionResult:
        name = spec.exchange.name
        if name in self.blind:
            return LegExecutionResult(
                leg=spec,
                fills=(),
                outcome="failed",
                fallback_count=0,
                total_filled_qty=Decimal(0),
                total_fees_usd=Decimal(0),
                error="quote_source_error: no live quote",
            )
        fee = self.fees.get(name, Decimal("0.05"))
        fill = FillEvent(
            price=self.prices[name],
            qty=spec.quantity.abs,
            fee_usd=fee,
            fee_currency="USDT",
            is_maker=False,
            exchange_fill_id=f"sim-{name}",
            ts=_NOW,
        )
        return LegExecutionResult(
            leg=spec,
            fills=(fill,),
            outcome="filled",
            fallback_count=0,
            total_filled_qty=spec.quantity.abs,
            total_fees_usd=fee,
        )


def _identity(qty: str = "3.5") -> LiveMirrorIdentity:
    return LiveMirrorIdentity(
        position_id="live-abc",
        symbol=Symbol("ACEUSDT"),
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        long_quantity=Decimal(qty),
        short_quantity=Decimal(qty),
    )


def _port(
    executor: _FakeExecutor,
    positions: FakePositionRepository | None = None,
    trades: FakeTradeRepository | None = None,
) -> tuple[SimMirrorExecution, FakePositionRepository, FakeTradeRepository]:
    positions = positions if positions is not None else FakePositionRepository()
    trades = trades if trades is not None else FakeTradeRepository()
    port = SimMirrorExecution(
        executor=executor,
        uow_factory=make_uow_factory(positions, trades),
        clock=FakeClock(current=_NOW),
    )
    return port, positions, trades


# Unit


async def test_open_mirrored_fills_both_legs_at_current_quotes() -> None:
    executor = _FakeExecutor(prices={"aster": Decimal("1.010"), "binance": Decimal("1.000")})
    port, positions, _ = _port(executor)

    result = await port.open_mirrored(_identity())

    assert isinstance(result, MirrorOpened)
    assert result.long_fill_price == Decimal("1.010")
    assert result.short_fill_price == Decimal("1.000")
    saved = await positions.get(PositionId("live-abc"))
    # Live identity verbatim: exact quantities, exchanges, symbol, id.
    assert saved is not None
    assert saved.long_leg is not None and saved.long_leg.quantity.value == Decimal("3.5")
    assert saved.short_leg is not None and saved.short_leg.quantity.value == Decimal("-3.5")
    assert saved.is_open


async def test_no_validators_run() -> None:
    """The mirror makes no decisions: the module must not touch the decision stack - no use cases, no
    validators, no treasury, no scoring.
    """
    source = inspect.getsource(mod)
    for forbidden in (
        "OpenPositionUseCase",
        "ClosePositionUseCase",
        "EntryValidator",
        "treasury",
        "CompositeScorer",
        "OpportunityFilter",
    ):
        assert forbidden not in source, f"sim-execution must not reference {forbidden}"


async def test_close_mirrored_records_live_reason() -> None:
    executor = _FakeExecutor(prices={"aster": Decimal("1.02"), "binance": Decimal("0.99")})
    port, positions, trades = _port(executor)
    await port.open_mirrored(_identity())

    result = await port.close_mirrored("live-abc", "basis_diverged")

    assert isinstance(result, MirrorClosed)
    (trade,) = trades.appended
    assert trade.close_reason is ExitReason.BASIS_DIVERGED
    stored = await positions.get(PositionId("live-abc"))
    assert stored is not None and stored.is_closed
    assert stored.close_reason is ExitReason.BASIS_DIVERGED


async def test_unknown_live_reason_lands_in_manual_bucket() -> None:
    executor = _FakeExecutor(prices={"aster": Decimal("1.0"), "binance": Decimal("1.0")})
    port, _, trades = _port(executor)
    await port.open_mirrored(_identity())

    result = await port.close_mirrored("live-abc", "some_future_reason")

    assert isinstance(result, MirrorClosed)
    assert trades.appended[0].close_reason is ExitReason.MANUAL


async def test_fee_model_applies_per_venue() -> None:
    executor = _FakeExecutor(
        prices={"aster": Decimal("1.0"), "binance": Decimal("1.0")},
        fees={"aster": Decimal("0.30"), "binance": Decimal("0.10")},
    )
    port, positions, _ = _port(executor)

    result = await port.open_mirrored(_identity())

    assert isinstance(result, MirrorOpened)
    assert result.entry_fees_usd == Decimal("0.40")
    stored = await positions.get(PositionId("live-abc"))
    assert stored is not None and stored.fees_paid.amount == Decimal("0.40")


# Boundary: unquotable is a fact, not an error


async def test_unquotable_venue_returns_typed_result() -> None:
    executor = _FakeExecutor(prices={"binance": Decimal("1.0")}, blind=frozenset({"aster"}))
    port, positions, _ = _port(executor)

    result = await port.open_mirrored(_identity())

    assert result == Unquotable(venue="aster")
    assert await positions.get(PositionId("live-abc")) is None  # no half-mirror


async def test_partial_quote_pair_names_the_blind_leg() -> None:
    executor = _FakeExecutor(prices={"aster": Decimal("1.0")}, blind=frozenset({"binance"}))
    port, positions, _ = _port(executor)

    result = await port.open_mirrored(_identity())

    assert result == Unquotable(venue="binance")
    assert await positions.get(PositionId("live-abc")) is None


async def test_unquotable_close_keeps_the_mirror_open() -> None:
    executor = _FakeExecutor(prices={"aster": Decimal("1.0"), "binance": Decimal("1.0")})
    port, positions, trades = _port(executor)
    await port.open_mirrored(_identity())

    executor.blind = frozenset({"binance"})
    result = await port.close_mirrored("live-abc", "max_hold_exceeded")

    assert result == Unquotable(venue="binance")
    stored = await positions.get(PositionId("live-abc"))
    assert stored is not None and stored.is_open  # untouched; reconcile retries later
    assert trades.appended == []


# Idempotency: the lifecycle's ground


async def test_open_twice_is_one_mirror() -> None:
    executor = _FakeExecutor(prices={"aster": Decimal("1.0"), "binance": Decimal("1.0")})
    port, positions, _ = _port(executor)

    first = await port.open_mirrored(_identity())
    second = await port.open_mirrored(_identity())

    assert isinstance(first, MirrorOpened) and not first.already_existed
    assert isinstance(second, MirrorOpened) and second.already_existed
    assert await positions.get(PositionId("live-abc")) is not None


async def test_close_twice_returns_the_stored_close() -> None:
    executor = _FakeExecutor(prices={"aster": Decimal("1.0"), "binance": Decimal("1.0")})
    port, _, trades = _port(executor)
    await port.open_mirrored(_identity())

    first = await port.close_mirrored("live-abc", "manual")
    second = await port.close_mirrored("live-abc", "manual")

    assert isinstance(first, MirrorClosed) and not first.already_closed
    assert isinstance(second, MirrorClosed) and second.already_closed
    assert second.long_exit_price == first.long_exit_price
    assert len(trades.appended) == 1


async def test_close_without_mirror_returns_none() -> None:
    executor = _FakeExecutor(prices={})
    port, _, _ = _port(executor)
    assert await port.close_mirrored("never-seen", "manual") is None


# Behaviour: the fill model is an injection axis


async def test_swapping_fill_model_changes_only_this_module() -> None:
    """The port takes the executor by injection; a different fill model is a different constructor
    argument - nothing else in the mirror stack changes.
    """
    mid = _FakeExecutor(prices={"aster": Decimal("1.000"), "binance": Decimal("1.000")})
    crossed = _FakeExecutor(prices={"aster": Decimal("1.002"), "binance": Decimal("0.998")})
    port_mid, _, _ = _port(mid)
    port_crossed, _, _ = _port(crossed)

    a = await port_mid.open_mirrored(_identity())
    b = await port_crossed.open_mirrored(_identity())

    assert isinstance(a, MirrorOpened) and isinstance(b, MirrorOpened)
    assert a.long_fill_price != b.long_fill_price
    checker: MirroredExecution = port_mid  # structural conformance, mypy-enforced
    assert checker is port_mid


async def test_zero_fee_round_trip_skips_fee_recording() -> None:
    executor = _FakeExecutor(
        prices={"aster": Decimal("1.0"), "binance": Decimal("1.0")},
        fees={"aster": Decimal(0), "binance": Decimal(0)},
    )
    port, positions, _ = _port(executor)

    opened = await port.open_mirrored(_identity())
    closed = await port.close_mirrored("live-abc", "manual")

    assert isinstance(opened, MirrorOpened) and opened.entry_fees_usd == 0
    assert isinstance(closed, MirrorClosed) and closed.fees_paid_usd == 0
    stored = await positions.get(PositionId("live-abc"))
    assert stored is not None and stored.fees_paid.amount == 0


def test_vwap_of_no_fills_is_zero_not_a_crash() -> None:
    """Contract-violation guard: a 'filled' result with an empty fills tuple must degrade to zero, and
    zero never persists (the blind-leg check rejects unfilled legs before any price is used).
    """
    from bot.domain.value_objects.money import Quantity
    from bot.infrastructure.shadow.sim_execution import _vwap

    empty = LegExecutionResult(
        leg=LegSpec(
            side=Side.LONG, symbol=Symbol("ACEUSDT"), exchange=Exchange("aster"), quantity=Quantity(Decimal(1))
        ),
        fills=(),
        outcome="failed",
        fallback_count=0,
        total_filled_qty=Decimal(0),
        total_fees_usd=Decimal(0),
        error="no fills",
    )
    assert _vwap(empty) == Decimal(0)


async def test_open_mirror_ids_lists_only_open_mirrors() -> None:
    executor = _FakeExecutor(prices={"aster": Decimal("1.0"), "binance": Decimal("1.0")})
    port, _, _ = _port(executor)
    assert await port.open_mirror_ids() == []
    await port.open_mirrored(_identity())
    assert await port.open_mirror_ids() == ["live-abc"]
    await port.close_mirrored("live-abc", "manual")
    assert await port.open_mirror_ids() == []
