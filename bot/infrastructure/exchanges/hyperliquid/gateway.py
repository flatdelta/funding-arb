"""HyperliquidGateway - ExchangeGateway implementation for HL perps."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

import structlog

from bot.application.dto.balance import Balance
from bot.application.dto.exchange_position import ExchangePosition
from bot.application.dto.market_quote import MarketQuote
from bot.application.dto.order import (
    OrderRejectReason,
    OrderRequest,
    OrderResult,
    OrderSnapshot,
    OrderStatus,
    OrderType,
    SetLeverageResult,
)
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.hyperliquid.api import (
    TIF_ALO,
    TIF_GTC,
    TIF_IOC,
    AssetNotFoundError,
    HyperliquidApi,
)
from bot.infrastructure.exchanges.hyperliquid.client import HyperliquidAPIError
from bot.infrastructure.exchanges.hyperliquid.translation import (
    HYPERLIQUID_EXCHANGE,
    bot_client_order_id_to_hl_cloid,
    round_price_for_hl,
    side_to_hl_is_buy,
    to_hl_symbol,
    translate_hl_clearinghouse_to_balance,
    translate_hl_clearinghouse_to_positions,
    translate_hl_l2_book,
    translate_hl_open_order,
    translate_hl_order_response_status,
)


# How far through the book a synthetic market order may reach - same bound the
# ccxt path uses (ExchangeProfile.market_cross_bound).
_MARKET_CROSS_BOUND = Decimal("0.05")

logger = structlog.get_logger("bot.gateway.hyperliquid")


# Bot OrderTimeInForce -> HL TIF literal. Post-only translates to ALO
# (Add-Liquidity-Only) which rejects if it would cross the spread - HL's
# equivalent of binance/aster GTX.
def _bot_tif_to_hl(*, post_only: bool, time_in_force: str) -> str:
    if post_only:
        return TIF_ALO
    tif_map = {"GTC": TIF_GTC, "IOC": TIF_IOC, "FOK": TIF_IOC}
    return tif_map.get(time_in_force, TIF_GTC)


class HyperliquidGateway:
    """ExchangeGateway for Hyperliquid perps via the agent-PK signing path."""

    def __init__(self, api: HyperliquidApi, *, unified_margin: bool = False) -> None:
        self._api = api
        self._unified_margin = unified_margin

    # Properties

    @property
    def exchange(self) -> Exchange:
        return HYPERLIQUID_EXCHANGE

    # Lifecycle

    async def preload_markets(self) -> None:
        """Warm the asset-index cache so the hot path doesn't pay a /info round-trip on first order."""
        await self._api.ensure_assets_loaded()

    async def close(self) -> None:
        """Release the underlying HTTP session."""
        await self._api._c.close()

    # Quoting

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        coin = to_hl_symbol(symbol)
        raw = await self._api.l2_book(coin)
        return translate_hl_l2_book(raw)

    async def _crossing_price(self, request: OrderRequest) -> Decimal | None:
        """A price that fills like a market order on a venue without one."""
        try:
            quote = await self.get_quote(request.symbol)
        except Exception as exc:
            logger.warning(
                "hl_crossing_price_unavailable",
                symbol=request.symbol.value,
                error=repr(exc)[:200],
            )
            return None
        buying = request.side.value.lower() == "long"
        reference = quote.ask.value if buying else quote.bid.value
        if reference <= 0:  # pragma: no cover - MarketQuote's Price rejects non-positive
            return None
        crossed = reference * (Decimal(1) + _MARKET_CROSS_BOUND if buying else Decimal(1) - _MARKET_CROSS_BOUND)
        logger.info(
            "hl_market_order_priced_by_gateway",
            symbol=request.symbol.value,
            side=request.side.value,
            reference=str(reference),
            price=str(crossed),
        )
        return crossed

    # Trading

    async def place_order(self, request: OrderRequest) -> OrderResult:
        await self._api.ensure_assets_loaded()
        try:
            asset_index = self._api.asset_index(to_hl_symbol(request.symbol))
            asset_info = self._api.asset_info(to_hl_symbol(request.symbol))
        except AssetNotFoundError as exc:
            logger.warning(
                "hl_place_unknown_asset",
                exchange=HYPERLIQUID_EXCHANGE.name,
                symbol=request.symbol.value,
                error=str(exc),
            )
            return _rejected_result(request)

        is_buy = side_to_hl_is_buy(request.side)
        sz_decimals = int(asset_info["sz_decimals"])
        # MARKET-equivalent on HL: IOC limit at an aggressive price. The
        # gateway requires LIMIT semantics - caller supplies the price.
        if request.order_type is OrderType.MARKET:
            # HL has no MARKET type: an aggressive IOC limit stands in for one.
            #
            # Deriving it is the adapter's job - the same conclusion the ccxt
            # gateway reached for lighter earlier that day.
            price = request.limit_price.value if request.limit_price is not None else None
            if price is None:
                price = await self._crossing_price(request)
                if price is None:
                    return _rejected_result(request)
            rounded_price = round_price_for_hl(price, sz_decimals)
            tif = TIF_IOC
        else:
            assert request.limit_price is not None  # DTO __post_init__ guards
            rounded_price = round_price_for_hl(request.limit_price.value, sz_decimals)
            tif = _bot_tif_to_hl(post_only=request.post_only, time_in_force=request.time_in_force.value)
        # Strip trailing zeros so msgpack-pack canonicalises the same way on
        # signer/verifier (e.g. "50000.0" -> "50000" - HL recovers the action
        # hash from the wire string, not the Decimal value).
        price_str = format(rounded_price.normalize(), "f")
        # Size needs the same canonicalisation.
        size_str = format(request.quantity.abs.normalize(), "f")

        cloid: str | None = None
        if request.client_order_id:
            cloid = bot_client_order_id_to_hl_cloid(request.client_order_id)

        try:
            raw = await self._api.place_order(
                asset_index=asset_index,
                is_buy=is_buy,
                price=price_str,
                size=size_str,
                time_in_force=tif,
                reduce_only=request.reduce_only,
                client_order_id=cloid,
            )
        except HyperliquidAPIError as exc:
            logger.warning(
                "hl_place_rejected",
                exchange=HYPERLIQUID_EXCHANGE.name,
                symbol=request.symbol.value,
                client_order_id=request.client_order_id,
                error=str(exc)[:300],
            )
            reject = OrderRejectReason.WOULD_CROSS if request.post_only and _is_post_only_cross(exc) else None
            return _rejected_result(request, reject_reason=reject, reject_detail=str(exc)[:300])

        return _build_order_result(request, raw)

    async def cancel_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        if not client_order_id and not exchange_order_id:
            raise ValueError("cancel_order requires either client_order_id or exchange_order_id")

        await self._api.ensure_assets_loaded()
        asset_index = self._api.asset_index(to_hl_symbol(symbol))

        try:
            if exchange_order_id:
                raw = await self._api.cancel_order(asset_index=asset_index, order_id=int(exchange_order_id))
            else:
                assert client_order_id is not None
                cloid = bot_client_order_id_to_hl_cloid(client_order_id)
                raw = await self._api.cancel_order_by_client_id(asset_index=asset_index, client_order_id=cloid)
        except HyperliquidAPIError as exc:
            if _is_not_found(exc):
                return _not_found_snapshot(
                    symbol=symbol, client_order_id=client_order_id, exchange_order_id=exchange_order_id
                )
            raise

        # HL cancel response: ``{"status": "ok", "response": {"type": "cancel",
        # "data": {"statuses": ["success"|{"error": "..."}]}}}``. ``"success"``
        # => cancel landed; otherwise the order was already gone (filled or
        # already-cancelled - both NOT_FOUND from our view).
        statuses = _extract_statuses(raw)
        if statuses and statuses[0] == "success":
            return _cancelled_snapshot(
                symbol=symbol, client_order_id=client_order_id, exchange_order_id=exchange_order_id
            )
        return _not_found_snapshot(symbol=symbol, client_order_id=client_order_id, exchange_order_id=exchange_order_id)

    # Queries

    async def fetch_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        if not client_order_id and not exchange_order_id:
            raise ValueError("fetch_order requires either client_order_id or exchange_order_id")

        coin = to_hl_symbol(symbol)
        # Check resting orders first - most common case during a place->fetch
        # loop.
        open_orders = await self._api.open_orders()
        target_cloid = bot_client_order_id_to_hl_cloid(client_order_id) if client_order_id else None
        for entry in open_orders:
            if str(entry.get("coin")) != coin:
                continue
            if exchange_order_id and str(entry.get("oid")) == exchange_order_id:
                return translate_hl_open_order(entry, fallback_client_order_id=client_order_id)
            if target_cloid and str(entry.get("cloid")) == target_cloid:
                return translate_hl_open_order(entry, fallback_client_order_id=client_order_id)

        # Not resting -> check fills for a terminal state. user_fills returns
        # most-recent first; we accumulate matching fills to compute filled qty
        # + average price + total fees in one pass.
        fills = await self._api.user_fills()
        match = [
            f
            for f in fills
            if str(f.get("coin")) == coin
            and (
                (exchange_order_id and str(f.get("oid")) == exchange_order_id)
                or (target_cloid and str(f.get("cloid")) == target_cloid)
            )
        ]
        if not match:
            return _not_found_snapshot(
                symbol=symbol,
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
            )

        return _filled_snapshot_from_fills(
            symbol=symbol,
            client_order_id=client_order_id or "",
            exchange_order_id=exchange_order_id or str(match[0].get("oid")),
            fills=match,
        )

    async def fetch_positions(self) -> list[ExchangePosition]:
        raw = await self._api.clearinghouse_state()
        return translate_hl_clearinghouse_to_positions(raw)

    async def fetch_balance(self) -> Balance:
        """On a default (non-unified) HL account this reads only the perp clearinghouseState - spot
        USDC is segregated and can't back perp margin. On a unified-margin account
        (``unified_margin=True``) we additionally read ``spotClearinghouseState`` and add spot USDC
        to ``total_equity`` and ``free_margin`` - HL pulls spot USDC into perp margin automatically
        when an order is placed, so the bot's "available collateral" view must include it.
        """
        raw = await self._api.clearinghouse_state()
        base = translate_hl_clearinghouse_to_balance(raw)
        if not self._unified_margin:
            return base
        spot_state = await self._api.spot_clearinghouse_state()
        spot_usdc = _extract_spot_usdc(spot_state)
        if spot_usdc == 0:
            return base
        return Balance(
            exchange=base.exchange,
            total_equity=Money(base.total_equity.amount + spot_usdc),
            used_margin=base.used_margin,
            free_margin=Money(base.free_margin.amount + spot_usdc),
            timestamp=base.timestamp,
            maintenance_margin=base.maintenance_margin,
        )

    # Configuration

    async def set_leverage(
        self,
        *,
        symbol: Symbol,
        leverage: int,
        margin_mode: str = "cross",
    ) -> SetLeverageResult:
        await self._api.ensure_assets_loaded()
        try:
            asset_index = self._api.asset_index(to_hl_symbol(symbol))
        except AssetNotFoundError as exc:
            return SetLeverageResult(requested=leverage, accepted=0, capped=False, error=str(exc)[:200])

        is_cross = margin_mode.lower() == "cross"
        try:
            await self._api.update_leverage(asset_index=asset_index, leverage=leverage, is_cross=is_cross)
        except HyperliquidAPIError as exc:
            if _is_leverage_idempotent_noop(exc):
                logger.info(
                    "hl_set_leverage_already_at_value",
                    exchange=HYPERLIQUID_EXCHANGE.name,
                    symbol=symbol.value,
                    requested=leverage,
                )
                return SetLeverageResult(requested=leverage, accepted=leverage, capped=False)
            logger.warning(
                "hl_set_leverage_rejected",
                exchange=HYPERLIQUID_EXCHANGE.name,
                symbol=symbol.value,
                requested=leverage,
                error=str(exc)[:200],
            )
            return SetLeverageResult(requested=leverage, accepted=0, capped=False, error=str(exc)[:200])

        return SetLeverageResult(requested=leverage, accepted=leverage, capped=False)

    # Funding sync

    async def fetch_order_fees(
        self,
        *,
        symbol: Symbol,
        client_order_id: str,
        exchange_order_id: str | None = None,
        placed_at_ms: int | None = None,
    ) -> Money | None:
        if not client_order_id or not client_order_id.strip():
            return None

        coin = to_hl_symbol(symbol)
        target_cloid = bot_client_order_id_to_hl_cloid(client_order_id)
        start_time = (placed_at_ms - 60_000) if placed_at_ms is not None else None
        try:
            fills = await self._api.user_fills(start_time_ms=start_time)
        except HyperliquidAPIError as exc:
            logger.warning(
                "hl_fetch_order_fees_failed",
                exchange=HYPERLIQUID_EXCHANGE.name,
                client_order_id=client_order_id,
                error=str(exc)[:200],
            )
            return None

        total = Decimal(0)
        matched = 0
        for f in fills:
            if str(f.get("coin")) != coin:
                continue
            matches_oid = exchange_order_id and str(f.get("oid")) == exchange_order_id
            matches_cloid = str(f.get("cloid")) == target_cloid
            if not (matches_oid or matches_cloid):
                continue
            fee_raw = f.get("fee")
            if fee_raw is None:
                continue
            total += Decimal(str(fee_raw))
            matched += 1

        if matched == 0:
            return None
        return Money(total)

    async def get_funding_payment_since(
        self,
        *,
        symbol: Symbol,
        since_exchange_order_id: str,
        position_opened_at: datetime | None = None,
    ) -> Money:
        coin = to_hl_symbol(symbol)
        # Lower bound = position open time.
        ref_time_ms: int | None = None
        if position_opened_at is not None:
            ref_time_ms = int(position_opened_at.timestamp() * 1000)
        elif since_exchange_order_id and since_exchange_order_id.strip():
            fills = await self._api.user_fills()
            for f in fills:
                if str(f.get("coin")) != coin:
                    continue
                if str(f.get("oid")) == since_exchange_order_id:
                    t = f.get("time")
                    if t is not None:
                        ref_time_ms = int(t)
                        break
        if ref_time_ms is None:
            return Money.zero()

        funding_rows = await self._api.user_funding_since(start_time_ms=ref_time_ms)
        total = Decimal(0)
        for row in funding_rows:
            raw_delta = row.get("delta")
            if not isinstance(raw_delta, dict):
                continue
            if str(raw_delta.get("coin")) != coin:
                continue
            # HL `usdc` field on funding deltas is the credit/debit in USDC
            # (signed - negative = paid, positive = received). Sign matches our
            # Money convention so pass through.
            total += Decimal(str(raw_delta.get("usdc", "0")))
        return Money(total)


# Helpers


def _is_not_found(exc: HyperliquidAPIError) -> bool:
    """HL doesn't use error codes - heuristic on message text. Cancel of a non-existent order surfaces
    as ``"Order was never placed"`` or ``"unknown oid"`` depending on path.
    """
    msg = str(exc).lower()
    return "never placed" in msg or "unknown oid" in msg or "order not found" in msg


def _is_post_only_cross(exc: HyperliquidAPIError) -> bool:
    """ALO (post-only) order would cross the spread -> rejection."""
    msg = str(exc).lower()
    return "post only" in msg or "would immediately match" in msg


# Substrings that mean "leverage call was a no-op because the value already
# matched the current setting" - treat as idempotent success rather than
# failure.
_HL_LEVERAGE_IDEMPOTENT_PHRASES = (
    "not modified",
    "no change",
    "no need to change",
    "already",
    "same value",
)


def _is_leverage_idempotent_noop(exc: HyperliquidAPIError) -> bool:
    msg = str(exc).lower()
    return any(phrase in msg for phrase in _HL_LEVERAGE_IDEMPOTENT_PHRASES)


def _extract_spot_usdc(spot_state: Any) -> Decimal:
    """Pull USDC balance from /info spotClearinghouseState response."""
    if not isinstance(spot_state, dict):  # pragma: no cover - HL invariant
        return Decimal(0)
    for entry in spot_state.get("balances", []) or []:
        if isinstance(entry, dict) and entry.get("coin") == "USDC":
            try:
                return Decimal(str(entry.get("total", "0")))
            except Exception:  # pragma: no cover - malformed numeric
                return Decimal(0)
    return Decimal(0)


def _extract_statuses(raw: Any) -> list[Any]:
    """Pull the ``statuses`` list out of an /exchange response, returning [] if the shape is unexpected
    (defensive - HL occasionally returns plain ``{"status": "ok"}`` for some action types).
    """
    if not isinstance(raw, dict):  # pragma: no cover - HL invariant: dict response
        return []
    response = raw.get("response")
    if not isinstance(response, dict):
        return []
    data = response.get("data")
    if not isinstance(data, dict):  # pragma: no cover - HL invariant: data present on order responses
        return []
    statuses = data.get("statuses")
    return statuses if isinstance(statuses, list) else []


_HL_IOC_UNFILLED_PHRASE = "could not immediately match"


def _build_order_result(request: OrderRequest, raw: Any) -> OrderResult:
    """Construct OrderResult from /exchange place_order response."""
    statuses = _extract_statuses(raw)
    if not statuses:
        return _rejected_result(request)
    parsed = translate_hl_order_response_status(statuses[0])
    status = parsed["status"]
    if (
        status is OrderStatus.REJECTED
        and request.order_type is OrderType.LIMIT
        and request.is_immediate
        and _HL_IOC_UNFILLED_PHRASE in str(parsed.get("error", "")).lower()
    ):
        return OrderResult(
            request=request,
            status=OrderStatus.CANCELLED,
            fill_price=None,
            filled_quantity=Quantity(Decimal(0)),
            fees_paid=Money.zero(),
            exchange_order_id=None,
            filled_at=None,
            reject_detail=str(parsed["error"])[:300],
        )
    if status is OrderStatus.FILLED:
        return OrderResult(
            request=request,
            status=OrderStatus.FILLED,
            fill_price=Price(parsed["avg_price"]) if parsed["avg_price"] > 0 else None,
            filled_quantity=Quantity(parsed["filled_qty"]),
            fees_paid=Money.zero(),  # fees come from user_fills via fetch_order_fees
            exchange_order_id=parsed.get("exchange_order_id"),
            filled_at=None,  # populated by fetch_order_fees / reconciler
        )
    if status is OrderStatus.OPEN:
        return OrderResult(
            request=request,
            status=OrderStatus.OPEN,
            fill_price=None,
            filled_quantity=Quantity(Decimal(0)),
            fees_paid=Money.zero(),
            exchange_order_id=parsed.get("exchange_order_id"),
            filled_at=None,
        )
    # REJECTED
    return _rejected_result(request)


def _rejected_result(
    request: OrderRequest,
    *,
    reject_reason: OrderRejectReason | None = None,
    reject_detail: str | None = None,
) -> OrderResult:
    return OrderResult(
        request=request,
        status=OrderStatus.REJECTED,
        fill_price=None,
        filled_quantity=Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        exchange_order_id=None,
        filled_at=None,
        reject_reason=reject_reason,
        reject_detail=reject_detail,
    )


def _not_found_snapshot(
    *,
    symbol: Symbol,
    client_order_id: str | None,
    exchange_order_id: str | None,
) -> OrderSnapshot:
    from datetime import UTC
    from datetime import datetime as _dt

    return OrderSnapshot(
        client_order_id=client_order_id or "",
        exchange_order_id=exchange_order_id,
        exchange=HYPERLIQUID_EXCHANGE,
        symbol=symbol,
        status=OrderStatus.NOT_FOUND,
        fill_price=None,
        filled_quantity=Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        filled_at=None,
        observed_at=_dt.now(tz=UTC),
    )


def _cancelled_snapshot(
    *,
    symbol: Symbol,
    client_order_id: str | None,
    exchange_order_id: str | None,
) -> OrderSnapshot:
    from datetime import UTC
    from datetime import datetime as _dt

    return OrderSnapshot(
        client_order_id=client_order_id or "",
        exchange_order_id=exchange_order_id,
        exchange=HYPERLIQUID_EXCHANGE,
        symbol=symbol,
        status=OrderStatus.CANCELLED,
        fill_price=None,
        filled_quantity=Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        filled_at=None,
        observed_at=_dt.now(tz=UTC),
    )


def _filled_snapshot_from_fills(
    *,
    symbol: Symbol,
    client_order_id: str,
    exchange_order_id: str,
    fills: list[dict[str, Any]],
) -> OrderSnapshot:
    """Aggregate HL fills for an order into one OrderSnapshot."""
    from datetime import UTC
    from datetime import datetime as _dt

    total_qty = Decimal(0)
    total_notional = Decimal(0)
    total_fee = Decimal(0)
    latest_ms = 0
    for f in fills:
        sz = _to_decimal(f.get("sz"))
        px = _to_decimal(f.get("px"))
        total_qty += sz
        total_notional += sz * px
        fee_raw = f.get("fee")
        if fee_raw is not None:
            total_fee += Decimal(str(fee_raw))
        t = f.get("time")
        if t is not None:
            latest_ms = max(latest_ms, int(t))

    avg = (total_notional / total_qty) if total_qty > 0 else Decimal(0)
    filled_at = _dt.fromtimestamp(latest_ms / 1000, tz=UTC) if latest_ms > 0 else None
    return OrderSnapshot(
        client_order_id=client_order_id,
        exchange_order_id=exchange_order_id,
        exchange=HYPERLIQUID_EXCHANGE,
        symbol=symbol,
        status=OrderStatus.FILLED,
        fill_price=Price(avg) if avg > 0 else None,
        filled_quantity=Quantity(total_qty),
        fees_paid=Money(total_fee),
        filled_at=filled_at,
        observed_at=_dt.now(tz=UTC),
    )


def _to_decimal(value: Any) -> Decimal:
    if value is None:  # pragma: no cover - HL invariant: numeric fields present
        return Decimal(0)
    try:
        return Decimal(str(value))
    except Exception:  # pragma: no cover - defensive
        return Decimal(0)
