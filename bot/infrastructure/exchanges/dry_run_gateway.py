"""Wraps a "real" ExchangeGateway (for quotes and funding data) but simulates order placement by
immediately filling at the current bid/ask. No actual orders are sent to the exchange.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import (
    OrderRequest,
    OrderResult,
    OrderSnapshot,
    OrderStatus,
    OrderType,
    SetLeverageResult,
)
from bot.application.ports.fee_provider import FeeProvider
from bot.application.services.simulated_venue_capital import SimulatedVenueCapital
from bot.domain.value_objects.money import Money, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from shared.simulated_orders import SIMULATED_ORDER_ID_PREFIX


class QuoteSource(Protocol):
    """Anything that can provide a quote. Usually the underlying real gateway."""

    async def get_quote(self, symbol: Symbol) -> MarketQuote: ...


# Default fake balance for dry-run mode. Large enough to never cause margin
# rejections in strategy testing; override with set_simulated_balance.
_DEFAULT_DRY_RUN_EQUITY = Money(Decimal("100000"))


class FundingNotSimulatedError(RuntimeError):
    """The simulator has not computed this symbol's funding yet."""


class DryRunExchangeGateway:
    """Implements bot.application.ports.ExchangeGateway (simulated orders)."""

    def __init__(
        self,
        *,
        exchange_name: Exchange,
        quote_source: QuoteSource,
        fee_provider: FeeProvider,
        capital: SimulatedVenueCapital | None = None,
    ) -> None:
        self._exchange = exchange_name
        self._quotes = quote_source
        self._fees = fee_provider
        # When dry_run keeps books, the balance comes from them instead of the
        # flat fake below, and a starved venue can finally refuse.
        self._capital = capital
        self._order_counter = 0
        self._simulated_funding: dict[Symbol, Money] = {}
        # Placed-order registry for fetch_order / cancel_order. Keyed by both
        # client_order_id (if present) and exchange_order_id, so lookups by
        # either work.
        self._orders_by_id: dict[str, OrderSnapshot] = {}
        # Configurable fakes for fetch_positions / fetch_balance.
        self._simulated_positions: list[ExchangePosition] = []
        self._simulated_balance: Balance | None = None
        # set_leverage call recording (for tests / smoke runs) Each tuple:
        self._set_leverage_calls: list[tuple[str, int, str, int]] = []
        # Per-symbol cap override for tests; if a key matches the symbol passed
        # to set_leverage, that value becomes the accepted leverage instead of
        # the requested value (simulating an exchange cap).
        self._simulated_leverage_caps: dict[Symbol, int] = {}

    @property
    def exchange(self) -> Exchange:  # pragma: no cover - simple getter
        return self._exchange

    # Quoting

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        return await self._quotes.get_quote(symbol)

    # Trading

    async def place_order(self, request: OrderRequest) -> OrderResult:
        self._order_counter += 1
        quote = await self._quotes.get_quote(request.symbol)

        # Determine fill price
        touch = quote.ask if request.side is Side.LONG else quote.bid
        if request.order_type is OrderType.LIMIT and request.limit_price and request.is_immediate:
            limit = request.limit_price.value
            crossed = touch.value <= limit if request.side is Side.LONG else touch.value >= limit
            if not crossed:
                return self._cancelled_unfilled(request)
            fill_price = touch
        elif request.order_type is OrderType.LIMIT and request.limit_price:
            fill_price = request.limit_price
        else:
            fill_price = touch

        # Estimate fees
        schedule = self._fees.get_fees(self._exchange)
        fee_rate = schedule.taker if request.order_type is OrderType.MARKET else schedule.maker
        notional = fill_price.value * request.quantity.value
        fee_amount = notional * fee_rate.fraction

        now = datetime.now(tz=UTC)
        exchange_order_id = f"{SIMULATED_ORDER_ID_PREFIX}{self._exchange.name}-{self._order_counter}"
        # When caller supplied a client_order_id, honour it; otherwise echo the
        # exchange id as the correlation handle so later fetch_order calls with
        # either id can still resolve.
        client_order_id = request.client_order_id or exchange_order_id

        # Record the snapshot before building the OrderResult so that any
        # follow-up fetch_order call sees it.
        snapshot = OrderSnapshot(
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
            exchange=self._exchange,
            symbol=request.symbol,
            status=OrderStatus.FILLED,
            fill_price=fill_price,
            filled_quantity=request.quantity,
            fees_paid=Money(fee_amount),
            filled_at=now,
            observed_at=now,
        )
        self._orders_by_id[client_order_id] = snapshot
        self._orders_by_id[exchange_order_id] = snapshot

        return OrderResult(
            request=request,
            status=OrderStatus.FILLED,
            fill_price=fill_price,
            filled_quantity=request.quantity,
            fees_paid=Money(fee_amount),
            exchange_order_id=exchange_order_id,
            filled_at=now,
        )

    def _cancelled_unfilled(self, request: OrderRequest) -> OrderResult:
        """An IOC whose limit the touch does not clear: the venue cancels it with nothing filled.
        Registered like any other order so a later fetch_order sees the same terminal state.
        """
        now = datetime.now(tz=UTC)
        exchange_order_id = f"{SIMULATED_ORDER_ID_PREFIX}{self._exchange.name}-{self._order_counter}"
        client_order_id = request.client_order_id or exchange_order_id
        snapshot = OrderSnapshot(
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
            exchange=self._exchange,
            symbol=request.symbol,
            status=OrderStatus.CANCELLED,
            fill_price=None,
            filled_quantity=Quantity(Decimal(0)),
            fees_paid=Money.zero(),
            filled_at=None,
            observed_at=now,
            reason="ioc_unfilled: touch outside the limit",
        )
        self._orders_by_id[client_order_id] = snapshot
        self._orders_by_id[exchange_order_id] = snapshot
        return OrderResult(
            request=request,
            status=OrderStatus.CANCELLED,
            fill_price=None,
            filled_quantity=Quantity(Decimal(0)),
            fees_paid=Money.zero(),
            exchange_order_id=exchange_order_id,
            filled_at=None,
            reject_detail=snapshot.reason,
        )

    async def cancel_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        key = self._require_id(client_order_id, exchange_order_id)
        snapshot = self._orders_by_id.get(key)
        if snapshot is None:
            return self._not_found(
                symbol=symbol,
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
            )
        # All dry-run orders fill immediately, so cancel is effectively a no-op
        # that returns the terminal state. Real exchanges behave the same way
        # when you try to cancel a filled order.
        return snapshot

    # Queries

    async def fetch_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        key = self._require_id(client_order_id, exchange_order_id)
        snapshot = self._orders_by_id.get(key)
        if snapshot is None:
            return self._not_found(
                symbol=symbol,
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
            )
        return snapshot

    async def fetch_positions(self) -> list[ExchangePosition]:
        return list(self._simulated_positions)

    async def fetch_balance(self) -> Balance:
        if self._simulated_balance is not None:
            return self._simulated_balance
        now = datetime.now(tz=UTC)
        if self._capital is not None:
            return await self._capital.balance(self._exchange, at=now)
        return Balance(
            exchange=self._exchange,
            total_equity=_DEFAULT_DRY_RUN_EQUITY,
            used_margin=Money.zero(),
            free_margin=_DEFAULT_DRY_RUN_EQUITY,
            timestamp=now,
        )

    # Configuration

    async def set_leverage(
        self,
        *,
        symbol: Symbol,
        leverage: int,
        margin_mode: str = "cross",
    ) -> SetLeverageResult:
        """No-op success - dry-run doesn't have a real exchange to call."""
        accepted = self._simulated_leverage_caps.get(symbol, leverage)  # pragma: no cover - dry-run set_leverage path
        self._set_leverage_calls.append(  # pragma: no cover
            (str(symbol), leverage, margin_mode, accepted),
        )
        return SetLeverageResult(  # pragma: no cover
            requested=leverage,
            accepted=accepted,
            capped=accepted < leverage,
        )

    # Funding sync

    async def fetch_order_fees(  # pragma: no cover - dry-run fee-reconciler probe; covered by integration
        self,
        *,
        symbol: Symbol,
        client_order_id: str,
        exchange_order_id: str | None = None,
        placed_at_ms: int | None = None,
    ) -> Money | None:
        snapshot = self._orders_by_id.get(client_order_id)
        if snapshot is None:
            return None
        return snapshot.fees_paid

    async def get_funding_payment_since(
        self,
        *,
        symbol: Symbol,
        since_exchange_order_id: str,
        position_opened_at: datetime | None = None,
    ) -> Money:
        """Cumulative funding the simulator has computed for this symbol."""
        funding = self._simulated_funding.get(symbol)
        if funding is None:
            raise FundingNotSimulatedError(
                f"{self._exchange.name}: no simulated funding for {symbol} yet "
                "(the simulate phase has not computed this position)"
            )
        return funding

    # Dry-run helpers (not part of the Protocol)

    def simulate_funding(self, symbol: Symbol, amount: Money) -> None:
        """Inject a simulated funding payment for the next query."""
        existing = self._simulated_funding.get(symbol, Money.zero())
        self._simulated_funding[symbol] = existing + amount

    def set_simulated_funding(self, symbol: Symbol, amount: Money) -> None:  # pragma: no cover - test injector
        """Replace cumulative simulated funding. Used by FundingSimulator."""
        self._simulated_funding[symbol] = amount

    def set_simulated_positions(self, positions: list[ExchangePosition]) -> None:  # pragma: no cover - test injector
        """Replace the list returned by fetch_positions."""
        self._simulated_positions = list(positions)

    def set_simulated_balance(self, balance: Balance | None) -> None:
        """Override the default fake balance. Pass None to restore default."""
        self._simulated_balance = balance

    def simulate_leverage_cap(self, symbol: Symbol, max_leverage: int) -> None:
        """Configure set_leverage to cap accepted leverage at `max_leverage` for this symbol.
        Subsequent set_leverage(symbol=..., leverage=N) calls return
        SetLeverageResult(accepted=min(N, max_leverage), capped=N > max_leverage).
        """
        self._simulated_leverage_caps[symbol] = max_leverage  # pragma: no cover - test injector

    def simulate_external_order(self, snapshot: OrderSnapshot) -> None:  # pragma: no cover - test-only injector helper
        self._orders_by_id[snapshot.client_order_id] = snapshot
        if snapshot.exchange_order_id is not None:
            self._orders_by_id[snapshot.exchange_order_id] = snapshot

    async def preload_markets(self) -> None:  # pragma: no cover - dry-run no-op (quote source loads on demand)
        """No-op in dry-run; the quote source loads markets on demand."""
        return

    async def close(self) -> None:  # pragma: no cover - shutdown hook
        """Close underlying quote source (CCXT session)."""
        if hasattr(self._quotes, "close"):
            await self._quotes.close()

    # Internal

    @staticmethod
    def _require_id(client_order_id: str | None, exchange_order_id: str | None) -> str:
        if client_order_id:
            return client_order_id
        if exchange_order_id:
            return exchange_order_id
        raise ValueError("cancel_order / fetch_order requires either client_order_id or exchange_order_id")

    def _not_found(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None,
        exchange_order_id: str | None,
    ) -> OrderSnapshot:
        now = datetime.now(tz=UTC)
        return OrderSnapshot(
            client_order_id=client_order_id or "",
            exchange_order_id=exchange_order_id,
            exchange=self._exchange,
            symbol=symbol,
            status=OrderStatus.NOT_FOUND,
            fill_price=None,
            filled_quantity=Quantity(Decimal(0)),
            fees_paid=Money.zero(),
            filled_at=None,
            observed_at=now,
            reason=None,
        )
