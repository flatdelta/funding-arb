"""A single Protocol covers both CEX (OKX, Binance) and DEX (Aster, Lighter) because use cases see them
identically. Differences (signer libraries, chain confirmations, RPC quirks) are infrastructure
details that this layer does not need to model.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import (
    OrderRequest,
    OrderResult,
    OrderSnapshot,
    SetLeverageResult,
)
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange, Symbol


class ExchangeGateway(Protocol):
    @property
    def exchange(self) -> Exchange:
        """The exchange this gateway serves. Constant for the gateway's lifetime."""
        ...

    # Quoting

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        """Top-of-book snapshot for `symbol`. Raises on network errors."""
        ...

    # Trading

    async def place_order(self, request: OrderRequest) -> OrderResult:
        """Submit an order. Blocks until the exchange confirms fill / rejection."""
        ...

    async def cancel_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        """Attempt to cancel a resting order. Returns the order's state after the cancel attempt -
        which may be CANCELLED (cancel landed), FILLED (order filled before cancel landed), or
        NOT_FOUND (exchange does not know the order).
        """
        ...

    # Queries

    async def fetch_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        """Current state of a specific order on the exchange. Symbol is required because many exchanges
        index orders by (symbol, id) pair.
        """
        ...

    async def fetch_positions(self) -> list[ExchangePosition]:
        """All currently open positions on this exchange for the configured account. May be empty."""
        ...

    async def fetch_balance(self) -> Balance:
        """Current account balance snapshot (total equity, used / free margin)."""
        ...

    # Configuration

    async def set_leverage(
        self,
        *,
        symbol: Symbol,
        leverage: int,
        margin_mode: str = "cross",
    ) -> SetLeverageResult:
        """Set per-symbol leverage and margin mode on this exchange."""
        ...

    # Funding sync

    async def fetch_order_fees(
        self,
        *,
        symbol: Symbol,
        client_order_id: str,
        exchange_order_id: str | None = None,
        placed_at_ms: int | None = None,
    ) -> Money | None: ...

    async def get_funding_payment_since(
        self,
        *,
        symbol: Symbol,
        since_exchange_order_id: str,
        position_opened_at: datetime | None = None,
    ) -> Money:
        """Cumulative funding received (signed) on `symbol` since the position opened. Used by
        AccrueFundingUseCase to synchronize exchange funding events into Position state.
        """
        ...
