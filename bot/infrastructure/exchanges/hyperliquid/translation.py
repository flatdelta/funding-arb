"""Translation layer: Hyperliquid native shapes <-> bot DTOs."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from eth_utils import keccak  # type: ignore[attr-defined]

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import OrderSnapshot, OrderStatus
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol


HYPERLIQUID_EXCHANGE = Exchange("hyperliquid")


__all__ = [
    "HYPERLIQUID_EXCHANGE",
    "bot_client_order_id_to_hl_cloid",
    "from_hl_symbol",
    "hl_side_from_str",
    "round_price_for_hl",
    "side_to_hl_is_buy",
    "to_hl_symbol",
    "translate_hl_clearinghouse_to_balance",
    "translate_hl_clearinghouse_to_positions",
    "translate_hl_l2_book",
    "translate_hl_open_order",
    "translate_hl_order_response_status",
]


# Symbol conversion

_QUOTE_SUFFIXES = ("USDT", "USDC", "USD")


def to_hl_symbol(bot_symbol: Symbol) -> str:
    """Bot ``"BTCUSDT"`` -> HL ``"BTC"``. Strips first matching quote suffix."""
    value = bot_symbol.value
    for suffix in _QUOTE_SUFFIXES:
        if value.endswith(suffix) and len(value) > len(suffix):
            return value[: -len(suffix)]
    return value


def from_hl_symbol(hl_coin: str) -> Symbol:
    """HL ``"BTC"`` -> bot ``"BTCUSDT"``. Always appends ``USDT`` (the bot's canonical quote suffix for
    cross-venue matching).
    """
    return Symbol(f"{hl_coin}USDT")


# Enum conversions


def side_to_hl_is_buy(side: Side) -> bool:
    """LONG -> True (buy), SHORT -> False (sell)."""
    return side is Side.LONG


def hl_side_from_str(hl_side: str) -> Side:
    """HL uses ``"B"`` for buy, ``"A"`` for ask/sell."""
    if hl_side == "B":
        return Side.LONG
    if hl_side == "A":
        return Side.SHORT
    raise ValueError(f"unknown HL side {hl_side!r}; expected 'B' or 'A'")


# Price precision


# HL_PERP_MAX_DECIMALS - perp price precision base from HL docs (MAX_DECIMALS=6
# for perps, 8 for spot). The actual allowed dp is ``max(0,
# HL_PERP_MAX_DECIMALS - szDecimals)``.
HL_PERP_MAX_DECIMALS = 6
# HL_PRICE_MAX_SIG_FIGS - additional constraint: <=5 significant figures total.
# Integer prices are exempt from this limit (per HL docs).
HL_PRICE_MAX_SIG_FIGS = 5


def round_price_for_hl(value: Decimal, sz_decimals: int) -> Decimal:
    """Round a price to HL's allowed precision for a perp."""
    max_decimals = max(0, HL_PERP_MAX_DECIMALS - sz_decimals)
    # Count sig figs used by the integer part. abs(value) < 1 -> no
    # integer-part digits consumed, full sig-fig budget for decimals.
    int_part_digits = len(str(int(abs(value)))) if abs(value) >= 1 else 0
    sig_fig_budget = max(0, HL_PRICE_MAX_SIG_FIGS - int_part_digits)
    decimals = min(max_decimals, sig_fig_budget)
    quant = Decimal(10) ** -decimals
    return value.quantize(quant)


# Client order id


def bot_client_order_id_to_hl_cloid(bot_client_order_id: str) -> str:
    """Deterministic hash of the bot's client_order_id to HL's 32-char hex cloid format (0x-prefixed).
    Same input -> same output, so the gateway can cancel/fetch by bot id without storing a mapping.
    """
    digest = keccak(text=bot_client_order_id)
    # HL cloid is 16 bytes (32 hex chars after 0x). Take first 16 of 32.
    return "0x" + digest[:16].hex()


# Order response status


def translate_hl_order_response_status(status_entry: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise one entry of ``response.data.statuses[i]`` to a structured dict the gateway can use to
    build an OrderResult.
    """
    if "filled" in status_entry:
        f = status_entry["filled"]
        return {
            "status": OrderStatus.FILLED,
            "filled_qty": _decimal(f.get("totalSz")),
            "avg_price": _decimal(f.get("avgPx")),
            "exchange_order_id": str(f.get("oid")) if f.get("oid") is not None else None,
        }
    if "resting" in status_entry:
        r = status_entry["resting"]
        return {
            "status": OrderStatus.OPEN,
            "exchange_order_id": str(r.get("oid")) if r.get("oid") is not None else None,
        }
    if "error" in status_entry:
        return {
            "status": OrderStatus.REJECTED,
            "error": str(status_entry["error"]),
        }
    return {
        "status": OrderStatus.REJECTED,
        "error": f"unknown HL status entry shape: {status_entry!r}",
    }


# HL responses -> DTOs


def translate_hl_open_order(
    raw: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
    fallback_client_order_id: str | None = None,
) -> OrderSnapshot:
    """Convert one ``/info openOrders`` entry to OrderSnapshot."""
    now = observed_at or datetime.now(tz=UTC)
    coin = _as_str(raw.get("coin"))
    symbol = from_hl_symbol(coin) if coin else Symbol("UNKNOWN")

    orig = _decimal(raw.get("origSz"))
    remaining = _decimal(raw.get("sz"))
    filled = orig - remaining
    if filled < 0:  # pragma: no cover - HL invariant: sz <= origSz
        filled = Decimal(0)

    status = OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.OPEN

    return OrderSnapshot(
        client_order_id=_as_str(raw.get("cloid")) or (fallback_client_order_id or ""),
        exchange_order_id=str(raw["oid"]) if raw.get("oid") is not None else None,
        exchange=HYPERLIQUID_EXCHANGE,
        symbol=symbol,
        status=status,
        fill_price=None,
        filled_quantity=Quantity(filled),
        fees_paid=Money.zero(),
        filled_at=None,
        observed_at=now,
    )


def translate_hl_l2_book(
    raw: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> MarketQuote:
    """Convert ``/info l2Book`` response to MarketQuote."""
    now = observed_at or datetime.now(tz=UTC)
    coin = _as_str(raw.get("coin"))
    symbol = from_hl_symbol(coin) if coin else Symbol("UNKNOWN")

    levels = raw.get("levels") or []
    if not isinstance(levels, list) or len(levels) < 2:
        raise ValueError(f"HL l2Book missing levels for {coin!r}: {raw!r}")
    bids = levels[0] if isinstance(levels[0], list) else []
    asks = levels[1] if isinstance(levels[1], list) else []
    if not bids or not asks:
        raise ValueError(f"HL l2Book empty side for {coin!r}: bids={len(bids)}, asks={len(asks)}")
    best_bid = bids[0]
    best_ask = asks[0]
    bid_px = _decimal(best_bid.get("px"))
    ask_px = _decimal(best_ask.get("px"))
    if bid_px <= 0 or ask_px <= 0:
        raise ValueError(f"HL l2Book non-positive top-of-book for {coin!r}: bid={bid_px} ask={ask_px}")

    ts_ms = raw.get("time")
    timestamp = _from_ms(ts_ms) if ts_ms else now

    return MarketQuote(
        symbol=symbol,
        exchange=HYPERLIQUID_EXCHANGE,
        bid=Price(bid_px),
        ask=Price(ask_px),
        bid_quantity=Quantity(_decimal(best_bid.get("sz"))),
        ask_quantity=Quantity(_decimal(best_ask.get("sz"))),
        timestamp=timestamp or now,
    )


def translate_hl_clearinghouse_to_positions(
    raw: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> list[ExchangePosition]:
    """Extract open positions from ``clearinghouseState.assetPositions``."""
    now = observed_at or datetime.now(tz=UTC)
    out: list[ExchangePosition] = []
    asset_positions = raw.get("assetPositions") or []
    if not isinstance(asset_positions, list):  # pragma: no cover - HL invariant
        return out

    for entry in asset_positions:
        if not isinstance(entry, dict):
            continue
        pos = entry.get("position") or {}
        if not isinstance(pos, dict):
            continue
        szi = _decimal(pos.get("szi"))
        if szi == 0:
            continue
        coin = _as_str(pos.get("coin"))
        if not coin:
            continue
        entry_px = _decimal(pos.get("entryPx"))
        if entry_px <= 0:
            continue
        leverage_field = pos.get("leverage") or {}
        leverage = _decimal(leverage_field.get("value")) if isinstance(leverage_field, dict) else Decimal(1)
        if leverage <= 0:
            leverage = Decimal(1)

        out.append(
            ExchangePosition(
                exchange=HYPERLIQUID_EXCHANGE,
                symbol=from_hl_symbol(coin),
                quantity=Quantity(szi),
                entry_price=Price(entry_px),
                mark_price=None,  # HL doesn't return mark in assetPosition
                unrealized_pnl=Money(_decimal(pos.get("unrealizedPnl"))),
                leverage=leverage,
                observed_at=now,
            )
        )
    return out


def translate_hl_clearinghouse_to_balance(
    raw: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> Balance:
    """Map ``clearinghouseState.marginSummary`` to Balance DTO."""
    now = observed_at or datetime.now(tz=UTC)
    summary = raw.get("marginSummary") if isinstance(raw.get("marginSummary"), dict) else {}
    summary = summary or {}

    total = _decimal(summary.get("accountValue"))
    used = _decimal(summary.get("totalMarginUsed"))
    free = _decimal(raw.get("withdrawable"))
    maintenance = raw.get("crossMaintenanceMarginUsed")

    return Balance(
        exchange=HYPERLIQUID_EXCHANGE,
        total_equity=Money(total),
        used_margin=Money(used),
        free_margin=Money(free),
        timestamp=now,
        maintenance_margin=None if maintenance is None else Money(_decimal(maintenance)),
    )


# Helpers


def _decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):  # pragma: no cover - already-Decimal pass-through
        return value
    try:
        return Decimal(str(value))
    except Exception:  # pragma: no cover - defensive against unparsable HL numeric
        return Decimal(0)


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _from_ms(ms: Any) -> datetime | None:
    if ms is None:  # pragma: no cover - None-coalescing guard
        return None
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=UTC)
    except TypeError, ValueError:  # pragma: no cover - malformed-timestamp guard
        return None
