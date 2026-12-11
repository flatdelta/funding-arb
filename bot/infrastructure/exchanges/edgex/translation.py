"""Translation helpers between edgeX v2 payloads and the bot's DTOs."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import OrderSnapshot, OrderStatus
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol


EDGEX_EXCHANGE = Exchange("edgex")

# getPositionTransactionPage row type carrying a funding settlement (pinned by
# the official SDK's own tests: filterTypeList=SETTLE_FUNDING_FEE).
FUNDING_TX_TYPE = "SETTLE_FUNDING_FEE"


def to_edgex_contract_name(bot_symbol: str) -> str:
    """'BTCUSDT' -> 'BTCUSDC' (edgeX v2 is USDC-collateralised)."""
    base = bot_symbol[:-4] if bot_symbol.endswith("USDT") else bot_symbol
    return f"{base}USDC"


def from_edgex_contract_name(contract_name: str) -> str:
    """'BTCUSDC' -> 'BTCUSDT' (canonical bot symbol)."""
    base = contract_name[:-4] if contract_name.endswith("USDC") else contract_name
    return f"{base}USDT"


def dec(value: Any, default: Decimal | None = None) -> Decimal | None:
    """Tolerant Decimal: edgeX sends numeric strings; '' and None -> default."""
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    try:
        return Decimal(text)
    except InvalidOperation, ValueError:
        return default


def first_present(row: dict[str, Any], *keys: str) -> Any:
    """First non-empty value among candidate field spellings."""
    for key in keys:
        value = row.get(key)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


# Order status


# edgeX order lifecycle statuses observed across their v1/v2 APIs. Matching is
# on UPPERCASED containment so PARTIALLY_FILLED lands before FILLED.
def translate_order_status(raw_status: Any, *, cum_fill: Decimal, size: Decimal) -> OrderStatus:
    status = str(raw_status or "").upper()
    if "CANCEL" in status:
        # A canceled order that partially filled still reports CANCELLED - the
        # caller reads filled_quantity for the partial amount (same semantics
        # as the ccxt path).
        return OrderStatus.CANCELLED
    if "REJECT" in status or "EXPIRED" in status:
        return OrderStatus.REJECTED
    if "FILLED" in status and "UN" not in status:
        if "PART" in status:
            return OrderStatus.PARTIALLY_FILLED
        return OrderStatus.FILLED
    if status in ("OPEN", "PENDING", "NEW", "UNTRIGGERED", "UNFILLED"):
        if cum_fill > 0 and size > 0 and cum_fill < size:
            return OrderStatus.PARTIALLY_FILLED
        return OrderStatus.OPEN
    # Unknown spelling: infer from fill arithmetic rather than guessing.
    if size > 0 and cum_fill >= size:
        return OrderStatus.FILLED
    if cum_fill > 0:
        return OrderStatus.PARTIALLY_FILLED
    return OrderStatus.OPEN


def translate_order_row(
    row: dict[str, Any],
    *,
    symbol: Symbol,
    fallback_client_order_id: str | None = None,
) -> OrderSnapshot:
    """edgeX order object -> OrderSnapshot (field names tolerant)."""
    size = dec(first_present(row, "size", "orderSize"), Decimal(0)) or Decimal(0)
    cum_fill = dec(
        first_present(row, "cumFillSize", "cumMatchSize", "cumSuccessFillSize", "filledSize"),
        Decimal(0),
    ) or Decimal(0)
    # Average price: prefer an explicit field; else derive from cumulative fill
    # value / size (edgeX reports cumFillValue in collateral units).
    avg = dec(first_present(row, "avgFillPrice", "averagePrice", "avgPrice"))
    if avg is None:
        fill_value = dec(first_present(row, "cumFillValue", "cumMatchValue", "cumSuccessFillValue"))
        if fill_value is not None and cum_fill > 0:
            avg = fill_value / cum_fill
    fees = dec(first_present(row, "cumFillFee", "cumMatchFee", "cumSuccessFillFee", "fee"), Decimal(0)) or Decimal(0)

    status = translate_order_status(row.get("status"), cum_fill=cum_fill, size=size)

    filled_at: datetime | None = None
    if status is OrderStatus.FILLED:
        ts = dec(first_present(row, "updatedTime", "matchTime", "createdTime"))
        if ts is not None and ts > 0:
            filled_at = datetime.fromtimestamp(float(ts) / 1000.0, tz=UTC)
        else:
            filled_at = datetime.now(UTC)

    return OrderSnapshot(
        client_order_id=str(first_present(row, "clientOrderId", "clientId") or fallback_client_order_id or ""),
        exchange_order_id=str(first_present(row, "id", "orderId") or "") or None,
        exchange=EDGEX_EXCHANGE,
        symbol=symbol,
        status=status,
        fill_price=Price(avg) if avg is not None and avg > 0 else None,
        filled_quantity=Quantity(cum_fill),
        fees_paid=Money(fees),
        filled_at=filled_at,
        observed_at=datetime.now(UTC),
    )


# Quotes


def translate_depth_row(book: dict[str, Any], *, symbol: Symbol) -> MarketQuote:
    """getDepth row ({'bids': [{'price','size'},...], 'asks': [...]}) -> MarketQuote."""
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    if not bids or not asks:
        raise ValueError(f"edgex depth for {symbol.value} has an empty side (bids={len(bids)} asks={len(asks)})")
    best_bid = bids[0]
    best_ask = asks[0]
    bid_price = dec(best_bid.get("price"))
    ask_price = dec(best_ask.get("price"))
    if bid_price is None or ask_price is None:
        raise ValueError(f"edgex depth for {symbol.value} carries non-numeric prices")
    return MarketQuote(
        symbol=symbol,
        exchange=EDGEX_EXCHANGE,
        bid=Price(bid_price),
        ask=Price(ask_price),
        bid_quantity=Quantity(dec(best_bid.get("size"), Decimal(0)) or Decimal(0)),
        ask_quantity=Quantity(dec(best_ask.get("size"), Decimal(0)) or Decimal(0)),
        timestamp=datetime.now(UTC),
    )


# Positions / balance


def translate_position_rows(rows: list[Any]) -> list[ExchangePosition]:
    """getAccountPositions position list -> ExchangePosition list (flat skipped)."""
    out: list[ExchangePosition] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        contract_name = str(first_present(row, "contractName", "symbol") or "")
        raw_qty = dec(first_present(row, "openSize", "size", "positionSize"), Decimal(0)) or Decimal(0)
        side = str(first_present(row, "side", "positionSide") or "").upper()
        if raw_qty != 0 and side in ("SHORT", "SELL") and raw_qty > 0:
            raw_qty = -raw_qty
        if raw_qty == 0:
            continue
        entry = dec(first_present(row, "avgEntryPrice", "entryPrice", "openPrice"), Decimal(0)) or Decimal(0)
        mark = dec(first_present(row, "markPrice", "oraclePrice"))
        upnl = dec(first_present(row, "unrealizePnl", "unrealizedPnl", "openPnl"), Decimal(0)) or Decimal(0)
        leverage = dec(first_present(row, "leverage", "maxLeverage"), Decimal(1)) or Decimal(1)
        symbol_value = from_edgex_contract_name(contract_name) if contract_name else ""
        if not symbol_value:
            continue
        out.append(
            ExchangePosition(
                exchange=EDGEX_EXCHANGE,
                symbol=Symbol(symbol_value),
                quantity=Quantity(raw_qty),
                entry_price=Price(entry) if entry > 0 else Price(Decimal("0.00000001")),
                mark_price=Price(mark) if mark is not None and mark > 0 else None,
                unrealized_pnl=Money(upnl),
                leverage=leverage,
                observed_at=datetime.now(UTC),
            )
        )
    return out


def translate_account_asset(payload: dict[str, Any]) -> Balance:
    """The v2 payload nests per-collateral rows; USDC is the only collateral on edgeX perps. Tolerant
    walk: prefer explicit account-level totals, fall back to the first collateral row's amounts.
    """
    total = used = free = Decimal(0)
    account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
    candidates: list[dict[str, Any]] = []
    if isinstance(account, dict) and account:
        candidates.append(account)
    for key in ("collateralAssetModelList", "collateralList", "assetList"):
        rows = payload.get(key)
        if isinstance(rows, list):
            candidates.extend(r for r in rows if isinstance(r, dict))
    candidates.append(payload)

    for row in candidates:
        t = dec(first_present(row, "totalEquity", "total", "equity", "totalWalletBalance", "amount"))
        if t is None:
            continue
        total = t
        used = dec(
            first_present(row, "totalPositionMargin", "frozenAmount", "usedMargin", "positionMargin"),
            Decimal(0),
        ) or Decimal(0)
        f = dec(first_present(row, "availableAmount", "available", "availableBalance", "freeMargin"))
        free = f if f is not None else total - used
        break

    return Balance(
        exchange=EDGEX_EXCHANGE,
        total_equity=Money(total),
        used_margin=Money(used),
        free_margin=Money(free),
        timestamp=datetime.now(UTC),
    )


def sum_funding_rows(rows: list[Any]) -> Decimal:
    """Sum signed funding deltas from getPositionTransactionPage rows."""
    total = Decimal(0)
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("type") or "").upper() != FUNDING_TX_TYPE:
            continue
        delta = dec(first_present(row, "deltaAmount", "amount", "fundingFee", "settleAmount"), Decimal(0))
        total += delta or Decimal(0)
    return total
