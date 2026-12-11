from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.dto.order import OrderResult, OrderStatus
from bot.application.ports.notifier import Severity
from bot.application.use_cases.close_position import (
    Closed,
    CloseFailure,
    ClosePositionUseCase,
    CloseRequest,
    Urgency,
    urgency_for,
)
from bot.domain.entities.position import LegFill, Position
from bot.domain.entities.position_types import ExitReason, PositionState
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeEventBus,
    FakeExchangeGateway,
    FakeFeeProvider,
    FakeNotifier,
    FakePositionRepository,
    FakeTradeRepository,
    make_uow_factory,
)


ANCHOR = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _pair():
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _open_position():
    pos = Position.new(symbol=Symbol("BTCUSDT"), pair=_pair())
    pos.open(
        long_fill=LegFill(
            exchange="aster",
            side=Side.LONG,
            quantity=Quantity(Decimal("0.1")),
            price=Price.of("60000"),
        ),
        short_fill=LegFill(
            exchange="binance",
            side=Side.SHORT,
            quantity=Quantity(Decimal("-0.1")),
            price=Price.of("60010"),
        ),
        entry_slippage=SlippagePct.from_percent("-0.02"),
        occurred_at=ANCHOR,
    )
    pos.pull_events()
    return pos


def _build_uc(gateways, positions, trades, orders=None):
    return ClosePositionUseCase(
        uow_factory=make_uow_factory(positions, trades, orders),
        gateways=gateways,
        event_bus=FakeEventBus(),
        notifier=FakeNotifier(),
        clock=FakeClock(current=ANCHOR + timedelta(hours=2)),
        fee_provider=FakeFeeProvider(),
    )


def _gateways():
    return {
        Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
        Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
    }


class TestClose:
    @pytest.mark.asyncio
    async def test_happy_path_closes_and_records_trade(self):
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        pos = _open_position()
        await positions.save(pos)

        gateways = _gateways()
        # Give gateways quotes so default fill price works
        from bot.tests.unit.application._fakes.builders import quote

        gateways[Exchange("aster")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            mid_price="60100",
            anchor=ANCHOR,
        )
        gateways[Exchange("binance")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            mid_price="60110",
            anchor=ANCHOR,
        )

        uc = _build_uc(gateways, positions, trades)
        decision = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))
        assert isinstance(decision, Closed)
        assert decision.position.state is PositionState.CLOSED
        # Trade record appended
        assert len(trades.appended) == 1

    @pytest.mark.asyncio
    async def test_position_not_found(self):
        from bot.domain.entities.position_types import PositionId

        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        uc = _build_uc(_gateways(), positions, trades)
        decision = await uc.execute(
            CloseRequest(
                position_id=PositionId.generate(),
                reason=ExitReason.MANUAL,
            )
        )
        assert isinstance(decision, CloseFailure)
        assert "not found" in decision.reason

    @pytest.mark.asyncio
    async def test_already_closed_position(self):
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        pos = _open_position()
        pos.close(
            long_exit_price=Price.of("60100"),
            short_exit_price=Price.of("60110"),
            reason=ExitReason.MANUAL,
            occurred_at=ANCHOR + timedelta(hours=1),
        )
        await positions.save(pos)

        uc = _build_uc(_gateways(), positions, trades)
        decision = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))
        assert isinstance(decision, CloseFailure)
        assert "not open" in decision.reason

    @pytest.mark.asyncio
    async def test_long_close_fails(self):
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        pos = _open_position()
        await positions.save(pos)

        gateways = _gateways()

        async def long_fails(req):
            gateways[Exchange("aster")].placed.append(req)
            return OrderResult(
                request=req,
                status=OrderStatus.REJECTED,
                fill_price=None,
                filled_quantity=Quantity(Decimal(0)),
                fees_paid=Money.zero(),
                exchange_order_id=None,
                filled_at=None,
            )

        gateways[Exchange("aster")].place_order = long_fails
        # Give short a quote so its default fills
        from bot.tests.unit.application._fakes.builders import quote

        gateways[Exchange("binance")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            mid_price="60110",
            anchor=ANCHOR,
        )

        uc = _build_uc(gateways, positions, trades)
        decision = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL))
        assert isinstance(decision, CloseFailure)
        # Position remains OPEN (left for retry)
        stored = await positions.get(pos.id)
        assert stored.state is PositionState.OPEN


from bot.application.ports.executor import LegExecutionResult  # noqa: E402
from bot.application.services.maker_execution_policy import (  # noqa: E402
    FillEvent,
    LegSpec,
    MakerConfig,
)


class _FakeExecutor:
    """Scripted close-side executor; same shape as the open tests'."""

    def __init__(
        self,
        *,
        long_result: LegExecutionResult | None = None,
        short_result: LegExecutionResult | None = None,
    ) -> None:
        self._long = long_result
        self._short = short_result
        self.execute_paired_calls: list[tuple[LegSpec, LegSpec, MakerConfig]] = []

    async def execute_leg(self, spec, config):  # pragma: no cover - unused
        raise NotImplementedError

    async def execute_paired(self, long_spec, short_spec, config):
        self.execute_paired_calls.append((long_spec, short_spec, config))
        assert self._long is not None
        assert self._short is not None
        return self._long, self._short


def _filled_close_result(spec: LegSpec, *, price: str = "60100") -> LegExecutionResult:
    fill = FillEvent(
        price=Decimal(price),
        qty=Decimal("0.1"),
        fee_usd=Decimal("0.01"),
        fee_currency="USDT",
        is_maker=True,
        exchange_fill_id=f"ex-close-{price}",
        ts=ANCHOR,
    )
    return LegExecutionResult(
        leg=spec,
        fills=(fill,),
        outcome="filled",
        fallback_count=0,
        total_filled_qty=fill.qty,
        total_fees_usd=fill.fee_usd,
    )


def _build_uc_with_executor(
    gateways,
    positions,
    trades,
    *,
    executor: _FakeExecutor,
    maker_config: MakerConfig,
    maker_halt_switch: object | None = None,
    orders=None,
):
    return ClosePositionUseCase(
        uow_factory=make_uow_factory(positions, trades, orders),
        gateways=gateways,
        event_bus=FakeEventBus(),
        notifier=FakeNotifier(),
        clock=FakeClock(current=ANCHOR + timedelta(hours=2)),
        fee_provider=FakeFeeProvider(),
        executor=executor,
        maker_config=maker_config,
        maker_halt_switch=maker_halt_switch,  # type: ignore[arg-type]
    )


class TestExecutorPath:
    @pytest.mark.asyncio
    async def test_routine_close_uses_executor_when_enabled(self) -> None:
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        pos = _open_position()
        await positions.save(pos)

        long_spec = LegSpec(
            side=Side.SHORT,  # unwind LONG = sell
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            quantity=Quantity(Decimal("0.1")),
            reduce_only=True,
        )
        short_spec = LegSpec(
            side=Side.LONG,  # unwind SHORT = buy back
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            quantity=Quantity(Decimal("0.1")),
            reduce_only=True,
        )
        executor = _FakeExecutor(
            long_result=_filled_close_result(long_spec, price="60100"),
            short_result=_filled_close_result(short_spec, price="60110"),
        )
        gateways = _gateways()
        uc = _build_uc_with_executor(
            gateways,
            positions,
            trades,
            executor=executor,
            maker_config=MakerConfig(enabled=True),
        )

        decision = await uc.execute(
            CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL),
        )

        assert isinstance(decision, Closed)
        # Executor was consulted; gateways did not see direct place_order.
        assert len(executor.execute_paired_calls) == 1
        assert len(gateways[Exchange("aster")].placed) == 0
        assert len(gateways[Exchange("binance")].placed) == 0

    @pytest.mark.asyncio
    async def test_emergency_close_bypasses_executor(self) -> None:
        """Even with executor + maker_config.enabled, an Emergency-urgency close goes straight to the
        legacy gateway-direct MARKET path - hedge integrity beats maker capture in distress
        scenarios.
        """
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        pos = _open_position()
        await positions.save(pos)

        gateways = _gateways()
        from bot.tests.unit.application._fakes.builders import quote

        gateways[Exchange("aster")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            mid_price="60100",
            anchor=ANCHOR,
        )
        gateways[Exchange("binance")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            mid_price="60110",
            anchor=ANCHOR,
        )

        executor = _FakeExecutor()  # would crash if called
        uc = _build_uc_with_executor(
            gateways,
            positions,
            trades,
            executor=executor,
            maker_config=MakerConfig(enabled=True),
        )

        decision = await uc.execute(
            CloseRequest(
                position_id=pos.id,
                reason=ExitReason.MANUAL,
                urgency=Urgency.EMERGENCY,
            ),
        )

        assert isinstance(decision, Closed)
        # Executor never called; gateways saw both MARKET orders.
        assert executor.execute_paired_calls == []
        assert len(gateways[Exchange("aster")].placed) == 1
        assert len(gateways[Exchange("binance")].placed) == 1

    @pytest.mark.asyncio
    async def test_routine_with_disabled_config_uses_legacy_path(self) -> None:
        """maker_config.enabled=False keeps the legacy gateway-direct flow active even on routine
        urgency.
        """
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        pos = _open_position()
        await positions.save(pos)

        gateways = _gateways()
        from bot.tests.unit.application._fakes.builders import quote

        gateways[Exchange("aster")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            mid_price="60100",
            anchor=ANCHOR,
        )
        gateways[Exchange("binance")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            mid_price="60110",
            anchor=ANCHOR,
        )

        executor = _FakeExecutor()  # would crash if called
        uc = _build_uc_with_executor(
            gateways,
            positions,
            trades,
            executor=executor,
            maker_config=MakerConfig(enabled=False),
        )

        decision = await uc.execute(
            CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL),
        )

        assert isinstance(decision, Closed)
        assert executor.execute_paired_calls == []

    @pytest.mark.asyncio
    async def test_executor_one_leg_failed_returns_close_failure(self) -> None:
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        pos = _open_position()
        await positions.save(pos)

        long_spec = LegSpec(
            side=Side.SHORT,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            quantity=Quantity(Decimal("0.1")),
            reduce_only=True,
        )
        short_spec = LegSpec(
            side=Side.LONG,
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            quantity=Quantity(Decimal("0.1")),
            reduce_only=True,
        )
        # Long unwind fills; short unwind fails.
        executor = _FakeExecutor(
            long_result=_filled_close_result(long_spec, price="60100"),
            short_result=LegExecutionResult(
                leg=short_spec,
                fills=(),
                outcome="failed",
                fallback_count=0,
                total_filled_qty=Decimal(0),
                total_fees_usd=Decimal(0),
                error="executor_failed: limit_rejected",
            ),
        )
        gateways = _gateways()
        uc = _build_uc_with_executor(
            gateways,
            positions,
            trades,
            executor=executor,
            maker_config=MakerConfig(enabled=True),
        )

        decision = await uc.execute(
            CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL),
        )

        assert isinstance(decision, CloseFailure)
        # Position remains OPEN for retry.
        stored = await positions.get(pos.id)
        assert stored.state is PositionState.OPEN

    @pytest.mark.asyncio
    async def test_executor_transport_exception_returns_close_failure(self) -> None:
        class _BoomExecutor(_FakeExecutor):
            async def execute_paired(self, long_spec, short_spec, config):
                raise ConnectionError("ws down")

        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        pos = _open_position()
        await positions.save(pos)

        executor = _BoomExecutor()
        gateways = _gateways()
        uc = _build_uc_with_executor(
            gateways,
            positions,
            trades,
            executor=executor,
            maker_config=MakerConfig(enabled=True),
        )

        decision = await uc.execute(
            CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL),
        )

        assert isinstance(decision, CloseFailure)
        assert "transport" in decision.reason


class _FakeMakerHaltSwitch:
    def __init__(self, halted: bool = False) -> None:
        self._halted = halted

    async def is_halted(self) -> bool:
        return self._halted

    async def halt(self, *, reason: str) -> None:  # pragma: no cover - test stub
        self._halted = True

    async def resume(self) -> None:  # pragma: no cover - test stub
        self._halted = False

    async def reason(self) -> str | None:  # pragma: no cover - test stub
        return None


class TestCloseExecutorKillSwitchGate:
    @pytest.mark.asyncio
    async def test_armed_kill_switch_bypasses_executor_on_routine_close(self) -> None:
        # ROUTINE close + executor wired + maker_config.enabled but
        # maker_halt_switch armed -> falls back to legacy MARKET close path.
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        pos = _open_position()
        await positions.save(pos)

        executor = _FakeExecutor()  # would assert-crash if execute_paired hit
        gateways = _gateways()
        uc = _build_uc_with_executor(
            gateways,
            positions,
            trades,
            executor=executor,
            maker_config=MakerConfig(enabled=True),
            maker_halt_switch=_FakeMakerHaltSwitch(halted=True),
        )

        decision = await uc.execute(
            CloseRequest(position_id=pos.id, reason=ExitReason.MANUAL),
        )

        assert isinstance(decision, Closed)
        # Executor MUST NOT be consulted on armed switch.
        assert executor.execute_paired_calls == []
        # Gateway-direct path placed reduce_only orders.
        for gw in gateways.values():
            placed_close = [req for req in gw.placed if getattr(req, "reduce_only", False)]
            assert len(placed_close) == 1


# urgency_for: exit-reason -> close urgency


# Partial-close retry idempotency (SIREN/ESPORTS close-retry bug)


from bot.domain.entities.order import Order  # noqa: E402
from bot.domain.entities.order_types import LegRole  # noqa: E402
from bot.tests.unit.application._fakes.ports import FakeOrderRepository  # noqa: E402


def _seed_filled_close_order(
    pos, *, leg_role: LegRole, exchange: str, side: Side, price: str, created_offset_min: int = 0
) -> Order:
    """A FILLED close order left behind by a prior partial-close attempt."""
    order = Order.new_pending(
        leg_role=leg_role,
        exchange=Exchange(exchange),
        symbol=Symbol("BTCUSDT"),
        side=side,
        order_type="market",
        quantity=Quantity(Decimal("0.1")),
        limit_price=None,
        position_id=pos.id,
        created_at=ANCHOR + timedelta(hours=1, minutes=created_offset_min),
    )
    order.mark_filled(
        exchange_order_id=f"prior-{leg_role.value}",
        fill_price=Price.of(price),
        filled_quantity=Quantity(Decimal("0.1")),
        fees_paid=Money(Decimal("0.05")),
        occurred_at=ANCHOR + timedelta(hours=1),
    )
    return order


class TestPartialCloseRetry:
    @pytest.mark.asyncio
    async def test_retry_does_not_resend_already_filled_short_leg(self):
        """Prior attempt: short filled, long failed."""
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        orders = FakeOrderRepository()
        pos = _open_position()
        await positions.save(pos)
        # Entry-leg order: filled, but not a close leg - must be ignored.
        await orders.save(
            _seed_filled_close_order(pos, leg_role=LegRole.OPEN_LONG, exchange="aster", side=Side.LONG, price="60000")
        )
        # Prior attempt's long close leg FAILED - non-FILLED close orders must
        # not count as fills (the leg is still open on the exchange).
        failed_long = Order.new_pending(
            leg_role=LegRole.CLOSE_LONG,
            exchange=Exchange("aster"),
            symbol=Symbol("BTCUSDT"),
            side=Side.SHORT,
            order_type="market",
            quantity=Quantity(Decimal("0.1")),
            limit_price=None,
            position_id=pos.id,
            created_at=ANCHOR + timedelta(hours=1),
        )
        failed_long.mark_rejected(error_code="rejected", error_message="boom", occurred_at=ANCHOR + timedelta(hours=1))
        await orders.save(failed_long)
        await orders.save(
            _seed_filled_close_order(
                pos, leg_role=LegRole.CLOSE_SHORT, exchange="binance", side=Side.LONG, price="60110"
            )
        )

        gateways = _gateways()
        from bot.tests.unit.application._fakes.builders import quote

        gateways[Exchange("aster")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            mid_price="60100",
            anchor=ANCHOR,
        )

        uc = _build_uc(gateways, positions, trades, orders)
        decision = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MAX_HOLD_EXCEEDED))

        assert isinstance(decision, Closed)
        assert len(gateways[Exchange("aster")].placed) == 1  # long re-sent
        assert len(gateways[Exchange("binance")].placed) == 0  # short not re-sent
        assert len(trades.appended) == 1
        assert trades.appended[0].short_exit_price == Price.of("60110")  # reused fill
        # No new close_short order was created for the retry.
        new_short_saves = [s for s in orders.saves if s["leg_role"] == "close_short" and s["state"] == "pending"]
        assert new_short_saves == []

    @pytest.mark.asyncio
    async def test_retry_with_both_legs_already_filled_finalizes_without_placing(self):
        """Both legs flat from prior attempts (e.g. finalize crashed) - the retry just finalizes, no
        orders are sent at all.
        """
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        orders = FakeOrderRepository()
        pos = _open_position()
        await positions.save(pos)
        await orders.save(
            _seed_filled_close_order(
                pos, leg_role=LegRole.CLOSE_LONG, exchange="aster", side=Side.SHORT, price="60095"
            )
        )
        await orders.save(
            _seed_filled_close_order(
                pos, leg_role=LegRole.CLOSE_SHORT, exchange="binance", side=Side.LONG, price="60110"
            )
        )

        gateways = _gateways()
        uc = _build_uc(gateways, positions, trades, orders)
        decision = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MAX_HOLD_EXCEEDED))

        assert isinstance(decision, Closed)
        assert len(gateways[Exchange("aster")].placed) == 0
        assert len(gateways[Exchange("binance")].placed) == 0
        stored = await positions.get(pos.id)
        assert stored.state is PositionState.CLOSED
        assert len(trades.appended) == 1
        assert trades.appended[0].long_exit_price == Price.of("60095")
        assert trades.appended[0].short_exit_price == Price.of("60110")

    @pytest.mark.asyncio
    async def test_earliest_filled_close_order_wins_over_duplicates(self):
        """Pre-fix retries left DUPLICATE filled close orders (SIREN had 5)."""
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        orders = FakeOrderRepository()
        pos = _open_position()
        await positions.save(pos)
        first = _seed_filled_close_order(
            pos, leg_role=LegRole.CLOSE_SHORT, exchange="binance", side=Side.LONG, price="60110"
        )
        await orders.save(first)
        dup = _seed_filled_close_order(
            pos,
            leg_role=LegRole.CLOSE_SHORT,
            exchange="binance",
            side=Side.LONG,
            price="60250",
            created_offset_min=5,  # later retry duplicate
        )
        await orders.save(dup)

        gateways = _gateways()
        from bot.tests.unit.application._fakes.builders import quote

        gateways[Exchange("aster")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("aster"),
            mid_price="60100",
            anchor=ANCHOR,
        )

        uc = _build_uc(gateways, positions, trades, orders)
        decision = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MAX_HOLD_EXCEEDED))

        assert isinstance(decision, Closed)
        assert trades.appended[0].short_exit_price == Price.of("60110")

    @pytest.mark.asyncio
    async def test_partial_retry_bypasses_executor(self):
        """A retry with one leg already flat must not go through the paired maker executor - the hedge
        is broken, the remaining leg closes direct MARKET.
        """
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        orders = FakeOrderRepository()
        pos = _open_position()
        await positions.save(pos)
        await orders.save(
            _seed_filled_close_order(
                pos, leg_role=LegRole.CLOSE_LONG, exchange="aster", side=Side.SHORT, price="60095"
            )
        )

        executor = _FakeExecutor()  # unconfigured: would assert if consulted
        gateways = _gateways()
        from bot.tests.unit.application._fakes.builders import quote

        gateways[Exchange("binance")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            mid_price="60110",
            anchor=ANCHOR,
        )

        uc = _build_uc_with_executor(
            gateways,
            positions,
            trades,
            executor=executor,
            maker_config=MakerConfig(enabled=True),
            orders=orders,
        )
        decision = await uc.execute(CloseRequest(position_id=pos.id, reason=ExitReason.MAX_HOLD_EXCEEDED))

        assert isinstance(decision, Closed)
        assert executor.execute_paired_calls == []
        assert len(gateways[Exchange("aster")].placed) == 0  # reused, not re-sent
        assert len(gateways[Exchange("binance")].placed) == 1  # direct MARKET
        assert trades.appended[0].long_exit_price == Price.of("60095")


# Close-stuck escalation


class TestCloseStuckEscalation:
    @pytest.mark.asyncio
    async def test_escalates_after_n_failures_reminds_then_recovers(self):
        """Full stuck-close lifecycle at the operator-notification surface: numbered ERRORs -> one
        CLOSE STUCK escalation -> silence -> periodic reminder -> INFO recovery notice once the
        close finally succeeds.
        """
        positions = FakePositionRepository()
        trades = FakeTradeRepository()
        orders = FakeOrderRepository()
        pos = _open_position()
        await positions.save(pos)

        gateways = _gateways()
        from bot.tests.unit.application._fakes.builders import quote

        # Short leg (binance) fills on the first attempt and is reused after.
        gateways[Exchange("binance")].quotes[Symbol("BTCUSDT")] = quote(
            symbol=Symbol("BTCUSDT"),
            exchange=Exchange("binance"),
            mid_price="60110",
            anchor=ANCHOR,
        )
        # Long leg (aster) keeps getting rejected until we flip the switch -
        # the SIREN shape: one leg flat, the other failing every tick.
        long_leg_broken = {"on": True}

        async def flaky_long(req):
            gateways[Exchange("aster")].placed.append(req)
            if long_leg_broken["on"]:
                return OrderResult(
                    request=req,
                    status=OrderStatus.REJECTED,
                    fill_price=None,
                    filled_quantity=Quantity(Decimal(0)),
                    fees_paid=Money.zero(),
                    exchange_order_id=None,
                    filled_at=None,
                )
            return OrderResult(
                request=req,
                status=OrderStatus.FILLED,
                fill_price=Price.of("60100"),
                filled_quantity=req.quantity,
                fees_paid=Money.zero(),
                exchange_order_id="aster-finally",
                filled_at=None,
            )

        gateways[Exchange("aster")].place_order = flaky_long

        clock = FakeClock(current=ANCHOR + timedelta(hours=2))
        notifier = FakeNotifier()
        uc = ClosePositionUseCase(
            uow_factory=make_uow_factory(positions, trades, orders),
            gateways=gateways,
            event_bus=FakeEventBus(),
            notifier=notifier,
            clock=clock,
            fee_provider=FakeFeeProvider(),
        )
        request = CloseRequest(position_id=pos.id, reason=ExitReason.MAX_HOLD_EXCEEDED)

        # Attempts 1-4: plain numbered ERRORs.
        for _ in range(4):
            assert isinstance(await uc.execute(request), CloseFailure)
        assert len(notifier.sent) == 4
        assert notifier.sent[0][0] is Severity.ERROR
        assert "(attempt 1/5)" in notifier.sent[0][1]
        assert "(attempt 4/5)" in notifier.sent[3][1]
        assert "CLOSE STUCK" not in notifier.sent[3][1]

        # Attempt 5: single escalation.
        await uc.execute(request)
        assert len(notifier.sent) == 5
        assert notifier.sent[4][0] is Severity.ERROR
        assert "CLOSE STUCK" in notifier.sent[4][1]
        assert "CLOSE STUCK (reminder)" not in notifier.sent[4][1]

        # Attempt 6 (still inside the remind window): silence.
        await uc.execute(request)
        assert len(notifier.sent) == 5

        # 7 hours later: one reminder, not one message per tick.
        clock.current += timedelta(hours=7)
        await uc.execute(request)
        assert len(notifier.sent) == 6
        assert "CLOSE STUCK (reminder)" in notifier.sent[5][1]

        # The long leg finally unwinds: Closed + INFO recovery notice.
        long_leg_broken["on"] = False
        decision = await uc.execute(request)
        assert isinstance(decision, Closed)
        assert notifier.sent[-1][0] is Severity.INFO
        assert "close recovered" in notifier.sent[-1][1]
        assert "after 7 failed attempts" in notifier.sent[-1][1]

        # Counter is reset: a hypothetical new failure starts from attempt 1.
        assert uc._failure_tracker.record_failure(pos.id).attempts == 1


class TestUrgencyFor:
    """basis_diverged / liquidity_lost / liquidated are distress exits -> taker (EMERGENCY); gradual
    exits keep maker capture (ROUTINE).
    """

    @pytest.mark.parametrize(
        "reason",
        [ExitReason.BASIS_DIVERGED, ExitReason.LIQUIDITY_LOST, ExitReason.LIQUIDATED],
    )
    def test_distress_reasons_are_emergency(self, reason: ExitReason) -> None:
        assert urgency_for(reason) is Urgency.EMERGENCY

    @pytest.mark.parametrize(
        "reason",
        [
            ExitReason.SPREAD_DECAYED,
            ExitReason.SPREAD_REVERSED,
            ExitReason.RATE_STOP_LOSS,
            ExitReason.MAX_HOLD_EXCEEDED,
            ExitReason.TAKE_PROFIT,
            ExitReason.MANUAL,
        ],
    )
    def test_gradual_reasons_are_routine(self, reason: ExitReason) -> None:
        assert urgency_for(reason) is Urgency.ROUTINE
