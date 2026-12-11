"""Translation layer: Aster V3 native format <-> bot DTOs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import (
    OrderRequest,
    OrderSnapshot,
    OrderStatus,
    OrderType,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


ASTER_EXCHANGE = Exchange("aster")


__all__ = [
    "ASTER_EXCHANGE",
    "aster_status_to_order_status",
    "from_aster_symbol",
    "order_request_to_aster_params",
    "side_to_aster",
    "to_aster_symbol",
    "translate_aster_account_to_balance",
    "translate_aster_book_ticker",
    "translate_aster_order",
    "translate_aster_position",
]


# Symbol conversion
# Both sides use "BTCUSDT" format - functions are effectively identity but keep
# the abstraction for symmetry and future-proofing.


def to_aster_symbol(bot_symbol: Symbol) -> str:
    """Bot Symbol -> Aster symbol string. Same format, unwrap .value."""
    return bot_symbol.value


def from_aster_symbol(aster_symbol: str) -> Symbol:
    """Aster symbol string -> bot Symbol."""
    return Symbol(aster_symbol)


# Enum conversions


def side_to_aster(side: Side) -> str:
    """LONG->BUY, SHORT->SELL. Aster uses the Binance-style uppercase."""
    return "BUY" if side is Side.LONG else "SELL"


def _order_type_to_aster(order_type: OrderType) -> str:
    """OrderType enum -> Aster's uppercase string."""
    mapping = {
        OrderType.LIMIT: "LIMIT",
        OrderType.MARKET: "MARKET",
    }
    return mapping[order_type]


_ASTER_STATUS_MAP: Mapping[str, OrderStatus] = {
    "NEW": OrderStatus.OPEN,
    "PARTIALLY_FILLED": OrderStatus.PARTIALLY_FILLED,
    "FILLED": OrderStatus.FILLED,
    "CANCELED": OrderStatus.CANCELLED,
    "EXPIRED": OrderStatus.CANCELLED,
    "REJECTED": OrderStatus.REJECTED,
}


def aster_status_to_order_status(
    aster_status: str | None,
    *,
    filled: Decimal,
    amount: Decimal,
) -> OrderStatus:
    """Map Aster status to bot OrderStatus, with the same defensive handling as
    ccxt_status_to_order_status: if Aster says 'NEW' but filled>0 (which happens when a fill races
    between placement ack and our query), we promote to PARTIALLY_FILLED so downstream logic treats
    it correctly.
    """
    if aster_status is None or aster_status == "":
        # Defensive: treat missing status same as CCXT translator does
        return OrderStatus.OPEN if filled == 0 else OrderStatus.PARTIALLY_FILLED

    status = aster_status.upper()
    mapped = _ASTER_STATUS_MAP.get(status, OrderStatus.OPEN)

    # Promote NEW -> PARTIALLY_FILLED when there's evidence of partial fill.
    # Aster typically reports PARTIALLY_FILLED promptly, but there's a race
    # window between "NEW with 0 fills" ack and the first trade.
    if mapped is OrderStatus.OPEN and filled > 0:
        return OrderStatus.PARTIALLY_FILLED
    # Similarly FILLED with no amount recorded is degenerate - keep as FILLED
    return mapped


# Request -> Aster params


def order_request_to_aster_params(request: OrderRequest) -> dict[str, Any]:
    """Build the kwargs dict for AsterV3Api.new_order from an OrderRequest."""
    params: dict[str, Any] = {
        "symbol": to_aster_symbol(request.symbol),
        "side": side_to_aster(request.side),
        "order_type": _order_type_to_aster(request.order_type),
        "quantity": str(request.quantity.abs),
    }
    if request.limit_price is not None:
        params["price"] = str(request.limit_price.value)
    # LIMIT orders require time_in_force on Aster. When post_only is set, use
    # GTX (post-only / "Good Till Crossing" - Aster forks Binance's enum).
    if request.order_type is OrderType.LIMIT:
        if request.post_only:
            params["time_in_force"] = "GTX"
        else:
            params["time_in_force"] = request.time_in_force.value
    return params


# Aster response -> DTOs


def translate_aster_order(
    raw: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
    fallback_client_order_id: str | None = None,
) -> OrderSnapshot:
    """Convert an Aster order dict (from new_order / query_order / cancel_order) to OrderSnapshot.
    Handles missing fields defensively - Aster can omit fields like `clientOrderId` when the caller
    didn't set one.
    """
    now = observed_at or datetime.now(tz=UTC)

    client_order_id = _as_str(raw.get("clientOrderId")) or (fallback_client_order_id or "")
    # orderId is numeric on Aster; we store as string for uniformity with other
    # gateways where IDs might be alphanumeric (OKX, etc.)
    exchange_order_id = _as_str(raw.get("orderId")) or None

    symbol_str = _as_str(raw.get("symbol"))
    symbol = from_aster_symbol(symbol_str) if symbol_str else Symbol("UNKNOWN")

    orig_qty = _decimal(raw.get("origQty"))
    filled = _decimal(raw.get("executedQty"))

    status = aster_status_to_order_status(
        _as_str(raw.get("status")) or None,
        filled=filled,
        amount=orig_qty,
    )

    # Aster returns both price (user's limit) and avgPrice (VWAP of fills). For
    # OrderSnapshot.fill_price we want avgPrice when the order has filled,
    # otherwise None.
    avg_price = _decimal(raw.get("avgPrice"))
    fill_price = Price(avg_price) if avg_price > 0 and filled > 0 else None

    # Aster doesn't include fees in order responses - those live in /userTrades
    # or /income. Leave zero here; a separate reconciler reads trades and
    # updates fees_paid on Position entities.
    fees_paid = Money.zero()

    # updateTime is when the order last transitioned. For filled orders this is
    # roughly the fill time; for NEW/CANCELED it's placement/ cancellation
    # time.
    update_time_ms = raw.get("updateTime") or raw.get("time")
    filled_at = _from_ms(update_time_ms) if (filled > 0 and update_time_ms) else None

    # NOTE: We do not set a `reason` field - OrderSnapshot doesn't have one in
    # the current DTO schema. Rejection reasons from Aster are logged at the
    # gateway layer (aster_place_rejected event) rather than propagated through
    # DTOs.

    return OrderSnapshot(
        client_order_id=client_order_id,
        exchange_order_id=exchange_order_id,
        exchange=ASTER_EXCHANGE,
        symbol=symbol,
        status=status,
        fill_price=fill_price,
        filled_quantity=Quantity(filled),
        fees_paid=fees_paid,
        filled_at=filled_at,
        observed_at=now,
    )


def translate_aster_position(
    raw: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> ExchangePosition:
    """Convert an Aster positionRisk dict to ExchangePosition."""
    now = observed_at or datetime.now(tz=UTC)

    symbol_str = _as_str(raw.get("symbol"))
    symbol = from_aster_symbol(symbol_str) if symbol_str else Symbol("UNKNOWN")

    # positionAmt is signed in Aster's response - positive long, negative
    # short, zero flat. We pass through to Quantity which also uses signed
    # semantics.
    signed_qty = _decimal(raw.get("positionAmt"))

    # entryPrice can legitimately be "0.0" when there's no position - Price VO
    # requires strictly positive. Handle gracefully: if we're translating a
    # flat position (shouldn't happen - fetch_positions should filter), use
    # 0.01 as a sentinel.
    entry_price_raw = _decimal(raw.get("entryPrice"))
    if entry_price_raw <= 0:
        # Defensive - Price requires positive, but fetch_positions filters
        # flats upstream so this branch should rarely hit. If it does, raise a
        # clearer error than Price's InvalidQuantityError.
        raise ValueError(
            f"Aster position with non-positive entryPrice: {raw!r}. "
            "Filter flats before calling translate_aster_position."
        )
    entry_price = Price(entry_price_raw)

    mark_price_raw = _decimal(raw.get("markPrice"))
    mark_price = Price(mark_price_raw) if mark_price_raw > 0 else None

    return ExchangePosition(
        exchange=ASTER_EXCHANGE,
        symbol=symbol,
        quantity=Quantity(signed_qty),
        entry_price=entry_price,
        mark_price=mark_price,
        unrealized_pnl=Money(_decimal(raw.get("unrealizedProfit"))),
        leverage=_decimal(raw.get("leverage")) or Decimal(1),
        observed_at=now,
    )


def translate_aster_account_to_balance(
    raw: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> Balance:
    """Convert Aster /fapi/v3/account response to Balance DTO."""
    now = observed_at or datetime.now(tz=UTC)

    total = _decimal(raw.get("totalMarginBalance"))
    used = _decimal(raw.get("totalInitialMargin"))
    free = _decimal(raw.get("availableBalance"))
    maintenance = raw.get("totalMaintMargin")

    return Balance(
        exchange=ASTER_EXCHANGE,
        total_equity=Money(total),
        used_margin=Money(used),
        free_margin=Money(free),
        timestamp=now,
        maintenance_margin=None if maintenance is None else Money(_decimal(maintenance)),
    )


def translate_aster_book_ticker(
    raw: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> MarketQuote:
    """Convert Aster /ticker/bookTicker single-symbol response to MarketQuote."""
    now = observed_at or datetime.now(tz=UTC)

    symbol_str = _as_str(raw.get("symbol"))
    symbol = from_aster_symbol(symbol_str) if symbol_str else Symbol("UNKNOWN")

    bid_price_raw = _decimal(raw.get("bidPrice"))
    ask_price_raw = _decimal(raw.get("askPrice"))
    # Price VO requires positive - if bid/ask is zero (empty orderbook on testnet),
    # we'd crash. This is a legitimate data condition so we need to surface it
    # clearly rather than leaking the low-level InvalidQuantityError.
    if bid_price_raw <= 0 or ask_price_raw <= 0:
        raise ValueError(
            f"Aster returned non-positive bid/ask for {symbol_str}: "
            f"bid={bid_price_raw}, ask={ask_price_raw}. "
            "Orderbook may be empty (common on testnet)."
        )

    ts_ms = raw.get("time")
    timestamp = _from_ms(ts_ms) if ts_ms else now

    return MarketQuote(
        symbol=symbol,
        exchange=ASTER_EXCHANGE,
        bid=Price(bid_price_raw),
        ask=Price(ask_price_raw),
        bid_quantity=Quantity(_decimal(raw.get("bidQty"))),
        ask_quantity=Quantity(_decimal(raw.get("askQty"))),
        timestamp=timestamp or now,
    )


# Helpers (mirror of ccxt_translation helpers)


def _decimal(value: Any) -> Decimal:
    """Best-effort Decimal conversion with 0 fallback."""
    if value is None:  # pragma: no cover - None-coalescing guard
        return Decimal(0)
    if isinstance(value, Decimal):  # pragma: no cover - already-Decimal pass-through
        return value
    try:
        return Decimal(str(value))
    except Exception:  # pragma: no cover - guard for unparsable Aster numeric
        return Decimal(0)


def _as_str(value: Any) -> str:
    """Coerce to string, empty for None (not 'None' literal)."""
    if value is None:  # pragma: no cover - None-coalescing guard
        return ""
    return str(value)


def _from_ms(ms: Any) -> datetime | None:
    """Unix milliseconds -> UTC datetime, with defensive error handling."""
    if ms is None:  # pragma: no cover - None-coalescing guard
        return None
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=UTC)
    except TypeError, ValueError:  # pragma: no cover - malformed-timestamp guard
        return None
