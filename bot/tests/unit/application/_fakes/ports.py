"""Fake implementations of application ports for use-case tests."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import OrderRequest, OrderResult, OrderSnapshot, OrderStatus, SetLeverageResult
from bot.application.ports.liquidity_checker import LegBook
from bot.application.ports.notifier import Severity
from bot.domain.entities.order import Order
from bot.domain.entities.order_fill import OrderFill
from bot.domain.entities.order_types import OrderId, OrderState
from bot.domain.entities.position import Position
from bot.domain.entities.position_types import PositionId, PositionState
from bot.domain.events.base import DomainEvent
from bot.domain.services.config import FeeSchedule
from bot.domain.services.rate_series import RateSeries
from bot.domain.value_objects.money import Money, Price
from bot.domain.value_objects.percentages import FeeRate, Ratio
from bot.domain.value_objects.symbol import Exchange, ExchangePair, Symbol


# Clock


@dataclass
class FakeClock:
    """Deterministic clock pinned to a specific datetime."""

    current: datetime = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current


# FeeProvider


@dataclass
class FakeFeeProvider:
    """Returns the same schedule for every exchange, or per-exchange overrides."""

    default: FeeSchedule = field(
        default_factory=lambda: FeeSchedule(maker=FeeRate.from_bps(2), taker=FeeRate.from_bps(5))
    )
    overrides: dict[Exchange, FeeSchedule] = field(default_factory=dict)

    def get_fees(self, exchange: Exchange) -> FeeSchedule:
        return self.overrides.get(exchange, self.default)


# LiquidityChecker


@dataclass
class FakeLiquidityChecker:
    fixed_score: Ratio = field(default_factory=Ratio.one)
    calls: list[tuple[Symbol, ExchangePair, Decimal]] = field(default_factory=list)
    books: dict[tuple[Symbol, Exchange], LegBook] = field(default_factory=dict)

    async def score(
        self,
        *,
        symbol: Symbol,
        pair: ExchangePair,
        notional_usd: Decimal,
    ) -> Ratio:
        self.calls.append((symbol, pair, notional_usd))
        return self.fixed_score

    def leg_book(self, *, symbol: Symbol, exchange: Exchange) -> LegBook | None:
        return self.books.get((symbol, exchange))


# RateRepository


@dataclass
class FakeRateRepository:
    """In-memory rate storage with two modes."""

    series: dict[tuple[Symbol, Exchange], RateSeries] = field(default_factory=dict)
    series_factory: Callable[..., RateSeries] | None = None

    async def get_series(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        until: datetime,
        lookback_days: int,
    ) -> RateSeries:
        # Factory mode: delegate to callback for time-aware series
        if self.series_factory is not None:
            return self.series_factory(
                symbol=symbol,
                exchange=exchange,
                until=until,
                lookback_days=lookback_days,
            )
        return self.series.get(
            (symbol, exchange),
            RateSeries.empty(symbol=symbol, exchange=exchange),
        )

    async def list_symbols_for_exchange(self, exchange: Exchange) -> list[Symbol]:
        return [s for (s, e) in self.series if e == exchange]

    async def list_exchanges_for_symbol(self, symbol: Symbol) -> list[Exchange]:
        return [e for (s, e) in self.series if s == symbol]


# ExchangeGateway


@dataclass
class FakeExchangeGateway:
    """Records orders and returns canned quote / fill data."""

    exchange_name: Exchange
    quotes: dict[Symbol, MarketQuote] = field(default_factory=dict)
    # Next order result to return, pop-able; if empty, a default filled result
    # is synthesized from the request.
    next_order_results: list[OrderResult] = field(default_factory=list)
    # Exceptions to raise from place_order (pop-able); takes precedence over
    # next_order_results.
    next_place_exceptions: list[BaseException] = field(default_factory=list)
    placed: list[OrderRequest] = field(default_factory=list)
    funding_payments: dict[Symbol, Money] = field(default_factory=dict)

    # Query-side state
    order_snapshots: dict[str, OrderSnapshot] = field(default_factory=dict)
    exchange_positions: list[ExchangePosition] = field(default_factory=list)
    balance: Balance | None = None
    cancel_calls: list[str] = field(default_factory=list)
    fetch_order_calls: list[str] = field(default_factory=list)
    # Pop-able exception queue for cancel_order - used by M9 stale-limit tests
    # that need to verify "transport error during cancel leaves order alone for
    # next sweep".
    next_cancel_exceptions: list[BaseException] = field(default_factory=list)

    # v6: set_leverage tracking.
    set_leverage_calls: list[tuple[str, int, str]] = field(default_factory=list)
    # When non-None for a given symbol, cap the accepted leverage at this value
    # (simulating exchange tier caps).
    simulated_leverage_caps: dict[Symbol, int] = field(default_factory=dict)
    # When True, set_leverage raises ConnectionError to simulate transport.
    next_set_leverage_exceptions: list[BaseException] = field(default_factory=list)

    # v8: fetch_order_fees state.
    fee_lookups: dict[str, Money | None] = field(default_factory=dict)
    fetch_order_fees_calls: list[tuple[str, str, int | None]] = field(default_factory=list)
    next_fetch_fees_exceptions: list[BaseException] = field(default_factory=list)

    @property
    def exchange(self) -> Exchange:
        return self.exchange_name

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        try:
            return self.quotes[symbol]
        except KeyError as err:
            raise RuntimeError(f"FakeExchangeGateway({self.exchange_name}): no quote configured for {symbol}") from err

    async def place_order(self, request: OrderRequest) -> OrderResult:
        self.placed.append(request)
        if self.next_place_exceptions:
            raise self.next_place_exceptions.pop(0)
        if self.next_order_results:
            return self.next_order_results.pop(0)
        # Default: fully filled at the current ask (or limit price for LIMIT)
        quote = self.quotes.get(request.symbol)
        fill_price = (
            request.limit_price if request.limit_price is not None else (quote.ask if quote else Price.of("1"))
        )
        return OrderResult(
            request=request,
            status=OrderStatus.FILLED,
            fill_price=fill_price,
            filled_quantity=request.quantity,
            fees_paid=Money.zero(),
            exchange_order_id=f"fake-{len(self.placed)}",
            filled_at=datetime(2026, 4, 16, 12, 0, tzinfo=UTC),
        )

    async def get_funding_payment_since(
        self,
        *,
        symbol: Symbol,
        since_exchange_order_id: str,
        position_opened_at: datetime | None = None,
    ) -> Money:
        return self.funding_payments.get(symbol, Money.zero())

    # Tests that don't exercise these leave the backing stores empty, so
    # fetch_order returns NOT_FOUND and fetch_positions returns [].

    async def cancel_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        key = client_order_id or exchange_order_id
        if key is None:
            raise ValueError("cancel_order requires client_order_id or exchange_order_id")
        if self.next_cancel_exceptions:
            raise self.next_cancel_exceptions.pop(0)
        self.cancel_calls.append(key)
        snapshot = self.order_snapshots.get(key)
        if snapshot is None:
            return _not_found_snapshot(self.exchange_name, symbol, client_order_id, exchange_order_id)
        return snapshot

    async def fetch_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        key = client_order_id or exchange_order_id
        if key is None:
            raise ValueError("fetch_order requires client_order_id or exchange_order_id")
        self.fetch_order_calls.append(key)
        snapshot = self.order_snapshots.get(key)
        if snapshot is None:
            return _not_found_snapshot(self.exchange_name, symbol, client_order_id, exchange_order_id)
        return snapshot

    async def fetch_positions(self) -> list[ExchangePosition]:
        return list(self.exchange_positions)

    async def fetch_balance(self) -> Balance:
        if self.balance is not None:
            return self.balance
        # Default: large free balance, like DryRun's default.
        now = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)
        return Balance(
            exchange=self.exchange_name,
            total_equity=Money(Decimal("100000")),
            used_margin=Money.zero(),
            free_margin=Money(Decimal("100000")),
            timestamp=now,
        )

    async def set_leverage(
        self,
        *,
        symbol: Symbol,
        leverage: int,
        margin_mode: str = "cross",
    ) -> SetLeverageResult:
        if self.next_set_leverage_exceptions:
            raise self.next_set_leverage_exceptions.pop(0)
        self.set_leverage_calls.append((str(symbol), leverage, margin_mode))
        cap = self.simulated_leverage_caps.get(symbol)
        if cap is None:
            return SetLeverageResult(requested=leverage, accepted=leverage, capped=False)
        if cap == 0:
            # Test-induced rejection.
            return SetLeverageResult(
                requested=leverage,
                accepted=0,
                capped=False,
                error="simulated leverage rejection",
            )
        accepted = min(leverage, cap)
        return SetLeverageResult(
            requested=leverage,
            accepted=accepted,
            capped=accepted < leverage,
        )

    async def fetch_order_fees(
        self,
        *,
        symbol: Symbol,
        client_order_id: str,
        exchange_order_id: str | None = None,
        placed_at_ms: int | None = None,
    ) -> Money | None:
        if self.next_fetch_fees_exceptions:
            raise self.next_fetch_fees_exceptions.pop(0)
        self.fetch_order_fees_calls.append((str(symbol), client_order_id, placed_at_ms))
        # Default behavior: None (lookup failed, caller falls back to estimate).
        return self.fee_lookups.get(client_order_id)

    def simulate_order(self, snapshot: OrderSnapshot) -> None:
        """Inject an OrderSnapshot for later fetch_order/cancel_order lookup."""
        self.order_snapshots[snapshot.client_order_id] = snapshot
        if snapshot.exchange_order_id is not None:
            self.order_snapshots[snapshot.exchange_order_id] = snapshot


def _not_found_snapshot(
    exchange: Exchange,
    symbol: Symbol,
    client_order_id: str | None,
    exchange_order_id: str | None,
) -> OrderSnapshot:
    return OrderSnapshot(
        client_order_id=client_order_id or "",
        exchange_order_id=exchange_order_id,
        exchange=exchange,
        symbol=symbol,
        status=OrderStatus.NOT_FOUND,
        fill_price=None,
        filled_quantity=_zero_qty(),
        fees_paid=Money.zero(),
        filled_at=None,
        observed_at=datetime(2026, 4, 16, 12, 0, tzinfo=UTC),
        reason=None,
    )


def _zero_qty():
    from bot.domain.value_objects.money import Quantity

    return Quantity(Decimal(0))


# Notifier


@dataclass
class FakeNotifier:
    sent: list[tuple[Severity, str]] = field(default_factory=list)

    async def send(self, *, severity: Severity, message: str) -> None:
        self.sent.append((severity, message))


# EventBus


@dataclass
class FakeEventBus:
    published: list[DomainEvent] = field(default_factory=list)

    async def publish(self, events: Iterable[DomainEvent]) -> None:
        for e in events:
            self.published.append(e)


# PositionRepository


@dataclass
class FakePositionRepository:
    _by_id: dict[PositionId, Position] = field(default_factory=dict)
    # Set by FakeUnitOfWork so the fee projection can be computed from the
    # orders, the way the SQL one is.
    orders: object | None = None

    async def get(self, position_id: PositionId) -> Position | None:
        return self._by_id.get(position_id)

    async def save(self, position: Position) -> None:
        self._by_id[position.id] = position

    async def list_by_state(self, state: PositionState) -> Sequence[Position]:
        return [p for p in self._by_id.values() if p.state is state]

    async def list_open(self) -> Sequence[Position]:
        return await self.list_by_state(PositionState.OPEN)

    async def exists_open_for_symbol(self, symbol: Symbol) -> bool:
        return any(p.state is PositionState.OPEN and p.symbol == symbol for p in self._by_id.values())

    # Funding and fees are projections owned by the ledger and the orders,
    # settled by the repository rather than by a whole-row save.
    async def refresh_funding_from_ledger(self, position_id: PositionId) -> Money:
        pos = self._by_id.get(position_id)
        return pos.funding_received if pos else Money.zero()

    async def add_fees(self, position_id: PositionId, delta: Money) -> None:
        return None

    async def refresh_fees_from_orders(self, position_id: PositionId) -> Money:
        pos = self._by_id.get(position_id)
        if pos is None:
            return Money.zero()
        if self.orders is None:
            return pos.fees_paid
        total = Money.zero()
        for order in self.orders._by_id.values():
            if order.position_id == position_id:
                total = total + order.fees_paid
        pos._fees_paid = total
        return total


# TradeRepository


@dataclass
class FakeTradeRepository:
    appended: list = field(default_factory=list)

    async def append(self, trade) -> None:
        self.appended.append(trade)

    async def list_since(self, closed_at_min):
        return sorted(
            [t for t in self.appended if t.closed_at >= closed_at_min],
            key=lambda t: t.closed_at,
        )


@dataclass
class FakeHaltSwitch:
    """In-memory HaltSwitch for use-case tests."""

    halted: bool = False
    reason_text: str | None = None
    halt_calls: list[str] = field(default_factory=list)
    resume_calls: int = 0

    async def is_halted(self) -> bool:
        return self.halted

    async def halt(self, *, reason: str) -> None:
        self.halted = True
        self.reason_text = reason
        self.halt_calls.append(reason)

    async def resume(self) -> None:
        self.halted = False
        self.reason_text = None
        self.resume_calls += 1

    async def reason(self) -> str | None:
        return self.reason_text if self.halted else None


# OrderRepository


@dataclass
class FakeOrderRepository:
    """Dict-backed order store."""

    _by_id: dict[OrderId, Order] = field(default_factory=dict)
    saves: list[dict] = field(default_factory=list)

    async def get(self, order_id: OrderId) -> Order | None:
        return self._by_id.get(order_id)

    async def get_by_client_order_id(self, client_order_id: str) -> Order | None:
        for order in self._by_id.values():
            if order.client_order_id == client_order_id:
                return order
        return None

    async def save(self, order: Order) -> None:
        self._by_id[order.id] = order
        self.saves.append(
            {
                "id": order.id.value,
                "client_order_id": order.client_order_id,
                "position_id": order.position_id.value if order.position_id is not None else None,
                "leg_role": order.leg_role.value,
                "state": order.state.value,
                "exchange": order.exchange.name,
                "symbol": order.symbol.value,
                "exchange_order_id": order.exchange_order_id,
                "error_code": order.error_code,
            }
        )

    async def list_by_position(self, position_id):
        return [o for o in self._by_id.values() if o.position_id == position_id]

    async def list_by_state(self, state: OrderState):
        return [o for o in self._by_id.values() if o.state is state]

    async def list_pending_or_submitted_older_than(self, *, cutoff):
        return [
            o
            for o in self._by_id.values()
            if o.state in (OrderState.PENDING, OrderState.SUBMITTED) and o.updated_at < cutoff
        ]

    async def list_unknown(self):
        return await self.list_by_state(OrderState.UNKNOWN)

    async def list_filled_since(self, *, since: datetime):
        return sorted(
            (
                o
                for o in self._by_id.values()
                if o.state in (OrderState.FILLED, OrderState.PARTIAL)
                and o.filled_at is not None
                and o.filled_at >= since
            ),
            key=lambda o: o.filled_at,  # type: ignore[arg-type, return-value]
        )


# OrderFillRepository


@dataclass
class FakeOrderFillRepository:
    """In-memory FillRepository for tests."""

    _by_order: dict[OrderId, list[OrderFill]] = field(default_factory=dict)

    async def record_fill(self, fill: OrderFill) -> None:
        existing = self._by_order.setdefault(fill.order_id, [])
        if any(f.exchange_fill_id == fill.exchange_fill_id for f in existing):
            return  # idempotent: duplicate is a no-op
        existing.append(fill)

    async def fetch_fills_for_order(self, order_id: OrderId) -> Sequence[OrderFill]:
        return sorted(self._by_order.get(order_id, []), key=lambda f: f.filled_at)

    async def total_filled_quantity(self, order_id: OrderId) -> Decimal:
        return sum((f.qty for f in self._by_order.get(order_id, [])), start=Decimal(0))

    async def total_fees(self, order_id: OrderId) -> Decimal:
        return sum((f.fee_usd for f in self._by_order.get(order_id, [])), start=Decimal(0))

    async def maker_taker_breakdown(
        self, order_id: OrderId
    ) -> tuple[Decimal, Decimal]:  # pragma: no cover - unused in reconcile tests
        fills = self._by_order.get(order_id, [])
        maker = sum((f.qty for f in fills if f.is_maker), start=Decimal(0))
        taker = sum((f.qty for f in fills if not f.is_maker), start=Decimal(0))
        return maker, taker

    async def fills_in_window(
        self, *, start: datetime, end: datetime
    ) -> Sequence[OrderFill]:  # pragma: no cover - unused in reconcile tests
        out = [f for fills in self._by_order.values() for f in fills if start <= f.filled_at < end]
        return sorted(out, key=lambda f: f.filled_at)

    async def maker_stats_since(
        self, since: datetime
    ):  # pragma: no cover - kill-switch monitor tests use their own stub
        from bot.application.ports.order_fill_repository import MakerExecutionStats

        all_fills = [f for fills in self._by_order.values() for f in fills if f.filled_at >= since]
        maker_qty = sum((f.qty for f in all_fills if f.is_maker), start=Decimal(0))
        taker_qty = sum((f.qty for f in all_fills if not f.is_maker), start=Decimal(0))
        maker_fee = sum((f.fee_usd for f in all_fills if f.is_maker), start=Decimal(0))
        taker_fee = sum((f.fee_usd for f in all_fills if not f.is_maker), start=Decimal(0))
        return MakerExecutionStats(
            fills_count=len(all_fills),
            maker_qty=maker_qty,
            taker_qty=taker_qty,
            maker_fee_usd=maker_fee,
            taker_fee_usd=taker_fee,
        )


# UnitOfWork


class FakeUnitOfWork:
    """Minimal UoW for tests."""

    def __init__(
        self,
        *,
        positions: FakePositionRepository,
        trades: FakeTradeRepository,
        orders: FakeOrderRepository | None = None,
        order_fills: FakeOrderFillRepository | None = None,
    ) -> None:
        self.positions = positions
        self.trades = trades
        self.orders = orders if orders is not None else FakeOrderRepository()
        self.positions.orders = self.orders
        self.order_fills = order_fills if order_fills is not None else FakeOrderFillRepository()
        self.commits = 0
        self.rollbacks = 0
        self._committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if exc_val is not None and not self._committed:
            await self.rollback()
        elif not self._committed:
            # Caller forgot to commit explicitly - rollback as per contract.
            await self.rollback()

    async def commit(self) -> None:
        self.commits += 1
        self._committed = True

    async def rollback(self) -> None:
        self.rollbacks += 1


def make_uow_factory(
    positions: FakePositionRepository,
    trades: FakeTradeRepository,
    orders: FakeOrderRepository | None = None,
    order_fills: FakeOrderFillRepository | None = None,
):
    """Returns a callable suitable as `uow_factory` for use cases."""
    shared_orders = orders if orders is not None else FakeOrderRepository()
    shared_order_fills = order_fills if order_fills is not None else FakeOrderFillRepository()

    def _factory():
        return FakeUnitOfWork(
            positions=positions,
            trades=trades,
            orders=shared_orders,
            order_fills=shared_order_fills,
        )

    return _factory


# InversionWatermarkStore


@dataclass
class FakeWatermarkStore:
    _data: dict[PositionId, datetime | None] = field(default_factory=dict)

    async def get(self, position_id: PositionId):
        return self._data.get(position_id)

    async def set(self, position_id: PositionId, at):
        self._data[position_id] = at


# FundingLedger


@dataclass
class FakeFundingLedger:
    _data: dict[tuple[PositionId, Exchange], Money] = field(default_factory=dict)
    recorded_at: dict[tuple[PositionId, Exchange], datetime] = field(default_factory=dict)
    now: datetime | None = None

    async def get_recorded(self, *, position_id: PositionId, exchange: Exchange) -> Money:
        return self._data.get((position_id, exchange), Money.zero())

    async def set_recorded(self, *, position_id: PositionId, exchange: Exchange, amount: Money):
        self._data[(position_id, exchange)] = amount
        if self.now is not None:
            self.recorded_at[(position_id, exchange)] = self.now

    async def last_recorded_at(self, *, position_id: PositionId, exchange: Exchange) -> datetime | None:
        return self.recorded_at.get((position_id, exchange))
