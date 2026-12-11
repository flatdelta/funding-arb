"""Translation layer: CCXT unified format <-> bot DTOs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.order import OrderSnapshot, OrderStatus
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol


__all__ = [
    "ccxt_status_to_order_status",
    "from_ccxt_symbol",
    "params_for_existing_client_id",
    "params_for_new_client_id",
    "sanitize_client_order_id_for_exchange",
    "to_ccxt_symbol",
    "translate_balance",
    "translate_order",
    "translate_position",
]


# Symbol conversion


def to_ccxt_symbol(bot_symbol: str) -> str:
    """'BTCUSDT' -> 'BTC/USDT:USDT' for USDT-margined perps."""
    if bot_symbol.endswith("USDT"):
        base = bot_symbol[:-4]
        return f"{base}/USDT:USDT"
    return bot_symbol  # pragma: no cover - non-USDT-perp passthrough; future-proofing


def from_ccxt_symbol(ccxt_symbol: str) -> str:
    # CCXT perp format: BASE/QUOTE:SETTLE
    pair = ccxt_symbol.split(":", 1)[0] if ":" in ccxt_symbol else ccxt_symbol  # 'BTC/USDT'
    return pair.replace("/", "")


def _bot_symbol_from_ccxt(ccxt_symbol: str, exchange: Exchange) -> str:
    """Venue-aware ccxt-symbol -> bot-symbol."""
    from bot.infrastructure.exchanges.profiles import try_profile_for

    profile = try_profile_for(exchange)
    if profile is not None:
        return profile.from_ccxt_symbol(ccxt_symbol)
    return from_ccxt_symbol(ccxt_symbol)  # pragma: no cover - unprofiled-venue fallback


# Client-order-id sanitization


def sanitize_client_order_id_for_exchange(exchange_name: str, client_order_id: str) -> str:
    """Transform an internal client_order_id into an exchange-acceptable form."""
    from bot.infrastructure.exchanges.profiles import try_profile_for

    profile = try_profile_for(Exchange(exchange_name))
    if profile is None:  # pragma: no cover - unknown-venue passthrough; profile registry covers known venues
        return client_order_id
    return profile.sanitize_client_order_id(client_order_id)


def params_for_new_client_id(exchange_name: str, client_order_id: str) -> dict[str, str]:
    """Params dict to include in create_order so the exchange stores our id."""
    from bot.infrastructure.exchanges.profiles import profile_for

    profile = profile_for(Exchange(exchange_name))
    sanitized = profile.sanitize_client_order_id(client_order_id)
    return {profile.place_order_param_key(): sanitized}


def params_for_existing_client_id(exchange_name: str, client_order_id: str) -> dict[str, str]:
    """Params dict to include in fetch_order / cancel_order to lookup by our id."""
    from bot.infrastructure.exchanges.profiles import profile_for

    profile = profile_for(Exchange(exchange_name))
    sanitized = profile.sanitize_client_order_id(client_order_id)
    return {profile.lookup_order_param_key(): sanitized}


# Status conversion


_CCXT_STATUS_MAP: Mapping[str, OrderStatus] = {
    "open": OrderStatus.OPEN,
    "canceled": OrderStatus.CANCELLED,
    "cancelled": OrderStatus.CANCELLED,
    "rejected": OrderStatus.REJECTED,
    "expired": OrderStatus.CANCELLED,
    # "closed" handled specially (could be FILLED or PARTIALLY_FILLED)
}


def ccxt_status_to_order_status(
    ccxt_status: str | None,
    *,
    filled: Decimal,
    amount: Decimal,
) -> OrderStatus:
    """Map CCXT order status to our OrderStatus."""
    if ccxt_status is None or ccxt_status == "":
        # CCXT occasionally returns empty status for resting orders
        return OrderStatus.OPEN if filled == 0 else OrderStatus.PARTIALLY_FILLED

    status = ccxt_status.lower()

    if status == "closed":
        if amount > 0 and filled >= amount:
            return OrderStatus.FILLED
        if filled > 0:
            return OrderStatus.PARTIALLY_FILLED
        # closed but nothing filled - treat as cancelled
        return OrderStatus.CANCELLED

    if (
        filled > 0 and status not in _CCXT_STATUS_MAP
    ):  # pragma: no cover - unknown-status with partial fill (live edge)
        return OrderStatus.PARTIALLY_FILLED
    if status == "open" and filled > 0:
        return OrderStatus.PARTIALLY_FILLED

    return _CCXT_STATUS_MAP.get(status, OrderStatus.OPEN)


# Translators


def translate_order(
    ccxt_order: Mapping[str, Any],
    *,
    exchange: Exchange,
    observed_at: datetime | None = None,
    fallback_client_order_id: str | None = None,
) -> OrderSnapshot:
    """Convert a CCXT unified order dict to an OrderSnapshot."""
    now = observed_at or datetime.now(tz=UTC)

    client_order_id = _as_str(ccxt_order.get("clientOrderId")) or (fallback_client_order_id or "")
    exchange_order_id = _as_str(ccxt_order.get("id")) or None

    symbol_str = _as_str(ccxt_order.get("symbol"))
    symbol = Symbol(_bot_symbol_from_ccxt(symbol_str, exchange)) if symbol_str else Symbol("UNKNOWN")

    amount = _decimal(ccxt_order.get("amount"))
    filled = _decimal(ccxt_order.get("filled"))

    status = ccxt_status_to_order_status(
        _as_str(ccxt_order.get("status")) or None,
        filled=filled,
        amount=amount,
    )

    avg_price = _decimal(ccxt_order.get("average"))
    price = _decimal(ccxt_order.get("price"))
    fill_price_val = avg_price if avg_price > 0 else price
    fill_price = Price(fill_price_val) if fill_price_val > 0 and filled > 0 else None

    fees_paid = _extract_fees(ccxt_order.get("fees"), ccxt_order.get("fee"))

    filled_at_ms = ccxt_order.get("lastUpdateTimestamp") or ccxt_order.get("timestamp")
    filled_at = _from_ms(filled_at_ms) if (filled > 0 and filled_at_ms) else None

    return OrderSnapshot(
        client_order_id=client_order_id,
        exchange_order_id=exchange_order_id,
        exchange=exchange,
        symbol=symbol,
        status=status,
        fill_price=fill_price,
        filled_quantity=Quantity(filled),
        fees_paid=fees_paid,
        filled_at=filled_at,
        observed_at=now,
        reason=_as_str(_info_dict(ccxt_order).get("rejectReason")) or None,
    )


def _info_dict(ccxt_order: Mapping[str, Any]) -> Mapping[str, Any]:
    info = ccxt_order.get("info")
    return info if isinstance(info, Mapping) else {}


def translate_position(
    ccxt_position: Mapping[str, Any],
    *,
    exchange: Exchange,
    observed_at: datetime | None = None,
) -> ExchangePosition:
    """Convert a CCXT unified position dict to ExchangePosition."""
    now = observed_at or datetime.now(tz=UTC)

    symbol_str = _as_str(ccxt_position.get("symbol"))
    symbol = Symbol(_bot_symbol_from_ccxt(symbol_str, exchange)) if symbol_str else Symbol("UNKNOWN")

    contracts = _decimal(ccxt_position.get("contracts"))
    side = _as_str(ccxt_position.get("side")).lower()
    signed_qty = contracts if side == "long" else -contracts

    entry_price = Price(_decimal(ccxt_position.get("entryPrice")))
    mark_price_raw = _decimal(ccxt_position.get("markPrice"))
    mark_price = Price(mark_price_raw) if mark_price_raw > 0 else None

    return ExchangePosition(
        exchange=exchange,
        symbol=symbol,
        quantity=Quantity(signed_qty),
        entry_price=entry_price,
        mark_price=mark_price,
        unrealized_pnl=Money(_decimal(ccxt_position.get("unrealizedPnl"))),
        leverage=_decimal(ccxt_position.get("leverage")) or Decimal(1),
        observed_at=now,
    )


_log = structlog.get_logger()


def translate_balance(
    ccxt_balance: Mapping[str, Any],
    *,
    exchange: Exchange,
    settlement_currency: str = "USDT",
    observed_at: datetime | None = None,
    equity: Decimal | None = None,
    maintenance_margin: Decimal | None = None,
) -> Balance:
    """Extract total / used / free equity for `settlement_currency` (typically USDT)."""
    now = observed_at or datetime.now(tz=UTC)

    # Top-level 'total'/'used'/'free' are per-currency dicts
    total_map = ccxt_balance.get("total") or {}
    used_map = ccxt_balance.get("used") or {}
    free_map = ccxt_balance.get("free") or {}

    total = _decimal(total_map.get(settlement_currency))
    used = _decimal(used_map.get(settlement_currency))
    free = _decimal(free_map.get(settlement_currency))

    # Some exchanges also expose per-currency sub-dicts with the same info
    if total == 0:
        per_currency = ccxt_balance.get(settlement_currency) or {}
        total = _decimal(per_currency.get("total"))
        used = _decimal(per_currency.get("used"))
        free = _decimal(per_currency.get("free"))

    # Asking for a currency the venue does not denominate in returns 0, which
    # is indistinguishable from a genuinely empty account - and an empty
    # account is a thing the bot acts on: it declares the venue starved, stops
    # trading it and asks treasury for a top-up.
    if total == 0 and any(_decimal(v) > 0 for v in total_map.values()):
        _log.warning(
            "balance_settlement_currency_absent",
            exchange=exchange.name,
            asked=settlement_currency,
            reported=sorted(k for k, v in total_map.items() if _decimal(v) > 0),
        )

    return Balance(
        exchange=exchange,
        total_equity=Money(total if equity is None else equity),
        used_margin=Money(used),
        free_margin=Money(free),
        timestamp=now,
        maintenance_margin=None if maintenance_margin is None else Money(maintenance_margin),
    )


# Helpers


def _decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):  # pragma: no cover - already-Decimal pass-through
        return value
    try:
        return Decimal(str(value))
    except Exception:  # pragma: no cover - guard for unparsable values
        return Decimal(0)


def _as_str(value: Any) -> str:
    if value is None:  # pragma: no cover - None-coalescing guard
        return ""
    return str(value)


def _from_ms(ms: Any) -> datetime | None:
    if ms is None:  # pragma: no cover - None-coalescing guard
        return None
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=UTC)
    except TypeError, ValueError:  # pragma: no cover - malformed timestamp guard
        return None


def _extract_fees(fees: Any, fee: Any) -> Money:
    """CCXT returns `fees` (list of {cost, currency}) and/or `fee` (single dict) - and its
    ``safe_order`` mirrors the same charge into both fields (``order['fees'] = reducedFees``;
    ``order['fee'] = reducedFees[0]``), so they must never be summed together: doing so recorded
    exactly 2x the venue's charge on every inline-fee venue (bybit, okx). Prefer the list (it can
    carry multiple currencies); fall back to the single dict only when the list carries no entries.
    """
    total = Decimal(0)
    counted = False
    if isinstance(fees, list):
        for f in fees:
            if isinstance(f, Mapping):  # pragma: no cover - CCXT-row shape guard
                total += _decimal(f.get("cost"))
                counted = True
    if not counted and isinstance(fee, Mapping):
        total += _decimal(fee.get("cost"))
    return Money(total)
