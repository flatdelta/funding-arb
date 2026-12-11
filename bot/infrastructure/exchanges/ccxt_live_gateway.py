"""CcxtLiveGateway - real ExchangeGateway backed by CCXT."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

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
from bot.infrastructure.exchanges.ccxt_translation import (
    params_for_existing_client_id,
    params_for_new_client_id,
    translate_balance,
    translate_order,
    translate_position,
)
from bot.infrastructure.exchanges.profile import (
    LEVERAGE_ERROR_TRADFI_PERPS_AGREEMENT_REQUIRED,
    POST_ONLY_ERROR_WOULD_CROSS,
    PositionFillResolution,
)
from bot.infrastructure.exchanges.profiles import profile_for


logger = structlog.get_logger("bot.gateway.ccxt")


# Statuses that mean "not yet settled" - keep polling.
_NON_TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.OPEN,
        OrderStatus.PARTIALLY_FILLED,
    }
)


def _needs_fill_reconcile(snapshot: OrderSnapshot) -> bool:
    """True while a MARKET order still needs the gateway to chase a fill."""
    if snapshot.status in _NON_TERMINAL_STATUSES:
        return True
    return snapshot.filled_quantity.value > 0 and snapshot.fill_price is None


def _place_time_status(request: OrderRequest, status: OrderStatus, filled: Decimal) -> OrderStatus:
    """Place-time reading of a terminal snapshot."""
    if request.is_immediate and status is OrderStatus.CANCELLED and filled > 0:
        return OrderStatus.PARTIALLY_FILLED
    return status


def _trade_matches_order(
    trade: dict[str, Any],
    *,
    exchange_order_id: str | None,
    client_order_id: str | None,
) -> bool:
    """Whether a ccxt trade row belongs to the given order."""
    info = trade.get("info") or {}
    if exchange_order_id is not None:
        trade_exch_id = str(trade.get("order")) if trade.get("order") is not None else None
        info_order_id = info.get("orderId") or info.get("ordId")
        info_order_id_str = str(info_order_id) if info_order_id is not None else None
        return trade_exch_id == exchange_order_id or info_order_id_str == exchange_order_id
    trade_client_id = info.get("clientOrderId") or info.get("clOrdId") or info.get("c") or trade.get("clientOrderId")
    return trade_client_id == client_order_id


# Page size for fetch_funding_history pagination.
_FUNDING_HISTORY_PAGE_LIMIT = 100


# CCXT errors signalling the order was explicitly rejected by the exchange (as
# opposed to a transport problem). Imported defensively - we keep
# runtime-imports so ccxt-absent test environments don't blow up loading this
# module.
def _ccxt_errors() -> tuple[type[Exception], ...]:
    """CCXT exception classes that represent EXPLICIT rejections by the exchange (as opposed to
    network/transport problems where we don't know if the order was placed).
    """
    try:
        import ccxt

        return (
            ccxt.InvalidOrder,
            ccxt.InsufficientFunds,
            ccxt.BadSymbol,
            ccxt.BadRequest,
            ccxt.OrderNotFound,
        )
    except ImportError:
        return ()


def _ccxt_order_rejection_errors() -> tuple[type[Exception], ...]:
    """Everything the venue can ANSWER with when submitting an order."""
    try:
        import ccxt

        return (ccxt.ExchangeError,)
    except ImportError:
        return ()


def _ccxt_business_errors() -> tuple[type[Exception], ...]:
    """Wider net than _ccxt_errors() - used by configuration calls (set_leverage, set_margin_mode,
    fetch_my_trades) which can raise BadRequest, NotSupported, ExchangeNotAvailable on common
    conditions not covered by the order-focused tuple above.
    """
    try:
        import ccxt

        return (ccxt.ExchangeError,)
    except ImportError:
        return ()


def _order_not_found_class() -> type[Exception] | None:
    try:
        import ccxt

        return cast("type[Exception]", ccxt.OrderNotFound)
    except ImportError:
        return None


class CcxtLiveGateway:
    """Implements bot.application.ports.ExchangeGateway via CCXT."""

    def __init__(
        self,
        *,
        exchange: Exchange,
        client: Any,  # ccxt.async_support.Exchange
        settlement_currency: str = "USDT",
        fill_poll_timeout_sec: float = 3.0,
        fill_poll_interval_sec: float = 0.2,
    ) -> None:
        self._exchange = exchange
        self._client = client
        self._settlement_currency = settlement_currency
        # Profile drives all per-venue behaviour (posSide, contract size,
        # leverage calls, error classification). Cached in __init__ so the
        # lookup is paid once, not on every order.
        self._profile = profile_for(exchange)
        # Polling knobs - overridden in tests, default production values leave
        # plenty of headroom for any reasonable CEX under load.
        self._fill_poll_timeout_sec = fill_poll_timeout_sec
        self._fill_poll_interval_sec = fill_poll_interval_sec

    @property
    def exchange(self) -> Exchange:
        return self._exchange

    # Quoting

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        ccxt_symbol = self._profile.to_ccxt_symbol(symbol.value)
        ticker = await self._client.fetch_ticker(ccxt_symbol)

        bid = _decimal(ticker.get("bid"))
        ask = _decimal(ticker.get("ask"))
        if bid <= 0 or ask <= 0:
            last = _decimal(ticker.get("last")) or _decimal(ticker.get("close"))
            if last > 0:
                bid = last if bid <= 0 else bid
                ask = last if ask <= 0 else ask

        return MarketQuote(
            symbol=symbol,
            exchange=self._exchange,
            bid=Price(bid),
            ask=Price(ask),
            bid_quantity=Quantity(_decimal(ticker.get("bidVolume"))),
            ask_quantity=Quantity(_decimal(ticker.get("askVolume"))),
            timestamp=datetime.now(tz=UTC),
        )

    # Trading

    async def _crossing_price(self, *, request: OrderRequest, ccxt_symbol: str) -> float:
        """A price that fills like a market order on a venue that has none."""
        # Read the book/ticker directly rather than through get_quote: that
        # helper returns a MarketQuote, whose Price rejects zero, so an
        # unquotable venue would surface as a domain invariant error instead of
        # the plain fact that there is nothing to cross.
        #
        # Venues flagged `ticker_has_bbo=False` (lighter) answer fetch_ticker
        # with no bid/ask at all - the public quote source already goes to the
        # orderbook for them, and so must this: a price crossed from `last` is
        # crossed from a trade that may be nowhere near the current book.
        buying = request.side.value.lower() == "long"
        reference = Decimal(0)
        if not self._profile.ticker_has_bbo:
            book = await self._client.fetch_order_book(ccxt_symbol, limit=1)
            levels = (book or {}).get("asks" if buying else "bids") or []
            if levels:
                reference = _decimal(levels[0][0])
        else:
            ticker = await self._client.fetch_ticker(ccxt_symbol)
            reference = _decimal(ticker.get("ask") if buying else ticker.get("bid"))
            if reference <= 0:
                reference = _decimal(ticker.get("last")) or _decimal(ticker.get("close"))
        if reference <= 0:
            raise ValueError(
                f"{self._exchange.name} has no quote for {request.symbol.value}; cannot price a market order"
            )
        bound = self._profile.market_cross_bound()
        crossed = reference * (Decimal(1) + bound) if buying else reference * (Decimal(1) - bound)
        priced = float(self._client.price_to_precision(ccxt_symbol, float(crossed)))
        logger.info(
            "market_order_priced_by_gateway",
            exchange=self._exchange.name,
            symbol=request.symbol.value,
            side=request.side.value,
            reference=str(reference),
            bound=str(bound),
            price=priced,
        )
        return priced

    async def place_order(self, request: OrderRequest) -> OrderResult:
        ccxt_symbol = self._profile.to_ccxt_symbol(request.symbol.value)
        side = "buy" if request.side.value.lower() == "long" else "sell"
        ccxt_type = "market" if request.order_type is OrderType.MARKET else "limit"

        # LIMIT price -> tickSize. CCXT keeps `precision.price` in the markets
        # cache loaded by preload_markets(); `price_to_precision` rounds to
        # that step and returns the canonical numeric string the venue expects.
        price_arg: float | None = None
        # Venues without a native MARKET type (lighter) demand a price on every
        # order - ccxt turns it into an aggressive IOC limit (HL semantics).
        #
        # The caller does not supply one.
        if request.order_type is OrderType.MARKET and self._profile.market_order_requires_price():
            if request.limit_price is not None:
                price_arg = float(self._client.price_to_precision(ccxt_symbol, float(request.limit_price.value)))
            else:
                price_arg = await self._crossing_price(request=request, ccxt_symbol=ccxt_symbol)
        if request.order_type is OrderType.LIMIT and request.limit_price is not None:
            raw_price = request.limit_price.value
            rounded_str = self._client.price_to_precision(ccxt_symbol, float(raw_price))
            price_arg = float(rounded_str)
            if Decimal(rounded_str) != raw_price:
                logger.info(
                    "ccxt_price_precision_applied",
                    exchange=self._exchange.name,
                    symbol=request.symbol.value,
                    raw=str(raw_price),
                    rounded=rounded_str,
                )

        params: dict[str, Any] = {}
        if request.client_order_id:
            params.update(params_for_new_client_id(self._exchange.name, request.client_order_id))

        # Hedge-mode posSide injection (OKX) - see ExchangeProfile. Profiles
        # for one-way venues (Binance/Aster) return params unchanged; OKX adds
        # the appropriate posSide and inverts on reduce_only so closes target
        # the correct bucket.
        params = self._profile.inject_position_side(
            side=request.side.value,
            reduce_only=request.reduce_only,
            params=params,
        )

        # reduceOnly belt-and-braces: when set, both Binance and OKX guarantee
        # the order can only reduce/close an existing position, never open a
        # new one. Defense-in-depth against accidental opens if our internal
        # state is stale (e.g. position already closed by liquidation but we
        # don't know yet).
        if request.reduce_only:
            params["reduceOnly"] = True

        # Post-only injection on LIMIT orders. The profile owns the per-venue
        # shape - Binance/Aster: timeInForce=GTX; OKX: postOnly param.
        if request.post_only and request.order_type is OrderType.LIMIT:
            if not self._profile.post_only_supported():
                logger.warning(
                    "ccxt_post_only_unsupported",
                    exchange=self._exchange.name,
                    symbol=request.symbol.value,
                    client_order_id=request.client_order_id,
                )
                return OrderResult(
                    request=request,
                    status=OrderStatus.REJECTED,
                    fill_price=None,
                    filled_quantity=Quantity(Decimal(0)),
                    fees_paid=Money.zero(),
                    exchange_order_id=None,
                    filled_at=None,
                    reject_reason=OrderRejectReason.UNKNOWN,
                )
            params = self._profile.apply_post_only(params)
        # Explicit IOC/FOK on a LIMIT. The profile owns the venue spelling
        # (ccxt's unified `timeInForce` everywhere but phemex).
        elif request.order_type is OrderType.LIMIT and request.is_immediate:
            params = self._profile.apply_time_in_force(params, request.time_in_force.value)

        # Token-units -> native (contracts on OKX, identity on Binance/ Aster).
        # Profile owns the per-venue conversion rule.
        contract_size = _contract_size_for(self._client, ccxt_symbol)
        amount_decimal = self._profile.convert_amount_to_native(contract_size, request.quantity.value)
        if amount_decimal != request.quantity.value:
            logger.info(
                "amount_native_conversion",
                exchange=self._exchange.name,
                symbol=request.symbol.value,
                tokens=str(request.quantity.value),
                contract_size=str(contract_size),
                native=str(amount_decimal),
            )
        amount = float(amount_decimal)

        # Position-delta fill resolution (phemex-class venues): the fill will
        # only be observable through fetch_positions, so capture the pre-order
        # position now - the delta against it is the fill proof. A failed
        # pre-read degrades to the regular poll path (None guard).
        pos_fill_cfg = self._profile.position_fill_resolution()
        pre_position: tuple[Decimal, Decimal | None] | None = None
        if pos_fill_cfg is not None and request.is_immediate:
            try:
                pre_position = await self._signed_position(ccxt_symbol)
            except Exception as exc:
                logger.warning(
                    "position_fill_pre_read_failed",
                    exchange=self._exchange.name,
                    symbol=request.symbol.value,
                    error=str(exc)[:150],
                )

        try:
            ccxt_order = await self._client.create_order(
                symbol=ccxt_symbol,
                type=ccxt_type,
                side=side,
                amount=amount,
                price=price_arg,
                params=params,
            )
        except _ccxt_order_rejection_errors() as exc:
            # Classify post-only-cross rejection separately from generic
            # exchange errors so the executor can trigger an immediate taker
            # fallback. Falls through to UNKNOWN otherwise.
            reject_reason = (
                OrderRejectReason.WOULD_CROSS
                if self._profile.classify_post_only_error(exc) == POST_ONLY_ERROR_WOULD_CROSS
                else None
            )
            logger.warning(
                "ccxt_place_rejected",
                exchange=self._exchange.name,
                symbol=request.symbol.value,
                client_order_id=request.client_order_id,
                error=type(exc).__name__,
                message=str(exc)[:300],
                reject_reason=str(reject_reason.value) if reject_reason else None,
            )
            return OrderResult(
                request=request,
                status=OrderStatus.REJECTED,
                fill_price=None,
                filled_quantity=Quantity(Decimal(0)),
                fees_paid=Money.zero(),
                exchange_order_id=None,
                filled_at=None,
                reject_reason=reject_reason,
                reject_detail=str(exc)[:300],
            )

        snapshot = translate_order(
            ccxt_order,
            exchange=self._exchange,
            fallback_client_order_id=request.client_order_id,
        )

        # Safety net for async fills: MARKET response still-open or
        # terminal-FILLED-without-price -> poll/reconcile.
        if request.is_immediate and _needs_fill_reconcile(snapshot) and self._supports_fetch_order():
            snapshot = await self._poll_until_terminal(
                symbol=request.symbol,
                client_order_id=request.client_order_id,
                exchange_order_id=snapshot.exchange_order_id,
                initial=snapshot,
            )

        if (
            pos_fill_cfg is not None
            and pre_position is not None
            and request.is_immediate
            and _needs_fill_reconcile(snapshot)
        ):
            snapshot = await self._resolve_fill_via_position_delta(
                request=request,
                snapshot=snapshot,
                ccxt_symbol=ccxt_symbol,
                native_qty=amount_decimal,
                pre_position=pre_position,
                cfg=pos_fill_cfg,
            )

        # Reverse the venue-native units back to tokens so the rest of the bot
        # (Position, persistence, PnL math) sees consistent units regardless of
        # exchange. Mirrors the tokens->native conversion above; profile
        # decides whether multiplication is needed (OKX) or it's identity
        # (Binance/Aster).
        filled_quantity = snapshot.filled_quantity
        if filled_quantity.value > 0:
            tokens = self._profile.convert_filled_to_tokens(contract_size, filled_quantity.value)
            if tokens != filled_quantity.value:
                filled_quantity = Quantity(tokens)

        return OrderResult(
            request=request,
            status=_place_time_status(request, snapshot.status, filled_quantity.value),
            fill_price=snapshot.fill_price,
            filled_quantity=filled_quantity,
            fees_paid=snapshot.fees_paid,
            exchange_order_id=snapshot.exchange_order_id,
            filled_at=snapshot.filled_at,
        )

    async def cancel_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        if not client_order_id and not exchange_order_id:
            raise ValueError("cancel_order requires either client_order_id or exchange_order_id")

        ccxt_symbol = self._profile.to_ccxt_symbol(symbol.value)
        params: dict[str, Any] = {}
        if client_order_id and not exchange_order_id:
            params.update(params_for_existing_client_id(self._exchange.name, client_order_id))

        not_found_cls = _order_not_found_class()

        try:
            ccxt_order = await self._client.cancel_order(
                id=exchange_order_id,
                symbol=ccxt_symbol,
                params=params,
            )
        except Exception as exc:
            if not_found_cls is not None and isinstance(exc, not_found_cls):
                return self._not_found(
                    symbol=symbol,
                    client_order_id=client_order_id,
                    exchange_order_id=exchange_order_id,
                )
            raise

        if not self._supports_fetch_order():
            await asyncio.sleep(0)  # yield so the venue applies the cancel tx
            return await self._fetch_order_via_open_orders_scan(
                symbol=symbol,
                ccxt_symbol=ccxt_symbol,
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
            )

        return translate_order(
            ccxt_order,
            exchange=self._exchange,
            fallback_client_order_id=client_order_id,
        )

    # Queries

    def _supports_fetch_order(self) -> bool:
        """False for venues whose ccxt class has no fetchOrder (lighter: create returns a tx hash,
        orders carry no queryable id).
        """
        has = getattr(self._client, "has", None)
        if not isinstance(has, dict):  # pragma: no cover - ccxt invariant
            return True
        return has.get("fetchOrder", True) is not False

    async def _fetch_order_via_open_orders_scan(
        self,
        *,
        symbol: Symbol,
        ccxt_symbol: str,
        client_order_id: str | None,
        exchange_order_id: str | None,
    ) -> OrderSnapshot:
        target_coid = self._profile.sanitize_client_order_id(client_order_id) if client_order_id else None
        try:
            open_orders = await self._client.fetch_open_orders(ccxt_symbol)
        except _ccxt_errors() as exc:
            logger.warning(
                "open_orders_scan_failed",
                exchange=self._exchange.name,
                symbol=symbol.value,
                error=str(exc)[:150],
            )
            open_orders = []
        for entry in open_orders or []:
            entry_id = str(entry.get("id")) if entry.get("id") is not None else None
            entry_coid = str(entry.get("clientOrderId")) if entry.get("clientOrderId") is not None else None
            if exchange_order_id and entry_id == str(exchange_order_id):
                return translate_order(entry, exchange=self._exchange, fallback_client_order_id=client_order_id)
            if target_coid and entry_coid == target_coid:
                return translate_order(entry, exchange=self._exchange, fallback_client_order_id=client_order_id)
        return self._not_found(
            symbol=symbol,
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
        )

    async def fetch_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        if not client_order_id and not exchange_order_id:
            raise ValueError("fetch_order requires either client_order_id or exchange_order_id")

        ccxt_symbol = self._profile.to_ccxt_symbol(symbol.value)

        # Venues without fetchOrder (lighter) answer order queries from an
        # open-orders scan instead: a resting order is found by our (sanitized)
        # client id or exchange id; anything not resting is NOT_FOUND -
        # terminal fills are proven by the position-delta / trades machinery,
        # never by order lookup, on such venues.
        if not self._supports_fetch_order():
            return await self._fetch_order_via_open_orders_scan(
                symbol=symbol,
                ccxt_symbol=ccxt_symbol,
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
            )

        params: dict[str, Any] = {}
        lookup_id = exchange_order_id
        if client_order_id and not exchange_order_id:
            params.update(params_for_existing_client_id(self._exchange.name, client_order_id))
            lookup_id = self._profile.lookup_order_id_placeholder()
        params.update(self._profile.extra_fetch_order_params())

        not_found_cls = _order_not_found_class()

        try:
            ccxt_order = await self._client.fetch_order(
                id=lookup_id,
                symbol=ccxt_symbol,
                params=params,
            )
        except Exception as exc:
            if not_found_cls is not None and isinstance(exc, not_found_cls):
                return self._not_found(
                    symbol=symbol,
                    client_order_id=client_order_id,
                    exchange_order_id=exchange_order_id,
                )
            raise

        return translate_order(
            ccxt_order,
            exchange=self._exchange,
            fallback_client_order_id=client_order_id,
        )

    async def fetch_positions(self) -> list[ExchangePosition]:
        """Open positions in BASE TOKENS, the unit the rest of the bot speaks."""
        raw = await self._client.fetch_positions()
        positions: list[ExchangePosition] = []
        for p in raw:
            contracts = _decimal(p.get("contracts"))
            if contracts == 0:
                continue
            pos = translate_position(p, exchange=self._exchange)
            if pos.is_flat:
                continue
            contract_size = _decimal(p.get("contractSize"))
            if contract_size <= 0:
                contract_size = _contract_size_for(self._client, str(p.get("symbol") or ""))
            tokens = self._profile.convert_filled_to_tokens(contract_size, pos.quantity.value)
            if tokens != pos.quantity.value:
                pos = replace(pos, quantity=Quantity(tokens))
            positions.append(pos)
        return positions

    async def fetch_balance(self) -> Balance:
        raw = await self._client.fetch_balance()
        # The profile knows where this venue keeps its uPnL-inclusive equity
        # and its maintenance margin; None means "ccxt's total is already
        # equity" / "not reported".
        return translate_balance(
            raw,
            exchange=self._exchange,
            settlement_currency=self._settlement_currency,
            equity=self._profile.account_equity(raw, settlement_currency=self._settlement_currency),
            maintenance_margin=self._profile.maintenance_margin(raw, settlement_currency=self._settlement_currency),
        )

    # Configuration

    async def set_leverage(
        self,
        *,
        symbol: Symbol,
        leverage: int,
        margin_mode: str = "cross",
    ) -> SetLeverageResult:
        """Set leverage and margin mode via CCXT's unified API."""
        ccxt_symbol = self._profile.to_ccxt_symbol(str(symbol))

        # Per-market mode resolution: some venues restrict margin mode per
        # market (lighter isolated-only listings). Best-effort market lookup -
        # resolution falls back to the requested mode when the market is
        # unknown.
        raw_market: dict | None = None
        try:
            raw_market = self._client.market(ccxt_symbol)
        except Exception:
            raw_market = None
        effective_mode = self._profile.resolve_margin_mode(margin_mode, raw_market)
        if effective_mode != margin_mode:
            logger.info(
                "margin_mode_resolved_per_market",
                exchange=self._exchange.name,
                symbol=str(symbol),
                requested=margin_mode,
                effective=effective_mode,
            )
            margin_mode = effective_mode

        # Step 1: margin mode. Some exchanges error if you try to change mode
        # while a position exists; we only call when explicitly requested and
        # treat "already this mode" as success.
        if not self._profile.margin_mode_call_supported():
            # Venue carries margin mode per order / per leverage call (MEXC
            # `openType`); a standalone set_margin_mode would be rejected and
            # needlessly fail the open. Skip straight to leverage.
            logger.debug(
                "set_margin_mode_skipped_by_profile",
                exchange=self._exchange.name,
                symbol=str(symbol),
            )
        else:
            try:
                mode_param = "cross" if margin_mode.lower() == "cross" else "isolated"
                extra_params = self._profile.margin_mode_extra_params(leverage)
                await self._client.set_margin_mode(mode_param, ccxt_symbol, params=extra_params)
            except _ccxt_business_errors() as exc:
                msg = str(exc).lower()
                # Both Binance and OKX return some flavor of "no need to change"
                # when the mode is already correct. Recognise common phrasings.
                if not any(phrase in msg for phrase in ("no need to change", "no change", "same as", "already")):
                    logger.warning(
                        "set_margin_mode_rejected",
                        exchange=self._exchange.name,
                        symbol=str(symbol),
                        requested_mode=margin_mode,
                        error=str(exc)[:200],
                    )
                    return SetLeverageResult(
                        requested=leverage,
                        accepted=0,
                        capped=False,
                        error=f"set_margin_mode failed: {exc!s}"[:200],
                    )

        leverage_calls = self._profile.leverage_calls(leverage)
        # Venues that carry margin mode inline in the leverage call (lighter,
        # gate) declare a `marginMode` key - substitute the per-market resolved
        # mode so both the standalone call above and the inline knob agree.
        leverage_calls = [
            {**params, "marginMode": margin_mode} if "marginMode" in params else params for params in leverage_calls
        ]

        response = None
        for params in leverage_calls:
            try:
                response = await self._client.set_leverage(leverage, ccxt_symbol, params=params)
            except _ccxt_business_errors() as exc:
                msg = str(exc).lower()
                if any(phrase in msg for phrase in ("no need to change", "no change", "already", "not modified")):
                    # Already at this leverage on this side. Idempotent success
                    # -- continue with next side (if OKX) or finish (if
                    # Binance).
                    continue
                # Profile-classified terminal errors take precedence over the
                # generic rejection path.
                error_kind = self._profile.classify_leverage_error(exc)
                if error_kind == LEVERAGE_ERROR_TRADFI_PERPS_AGREEMENT_REQUIRED:
                    logger.error(
                        "binance_tradfi_agreement_required",
                        symbol=str(symbol),
                        exchange=self._exchange.name,
                        error=str(exc)[:200],
                        hint="Add this symbol to data_ccxt/market/tradfi_symbols.json to prevent re-attempts (hot-reloaded, no restart).",
                    )
                    return SetLeverageResult(
                        requested=leverage,
                        accepted=0,
                        capped=False,
                        error=f"Binance TradFi-Perps agreement required for {symbol}",
                    )
                logger.warning(
                    "set_leverage_rejected",
                    exchange=self._exchange.name,
                    symbol=str(symbol),
                    requested=leverage,
                    error=str(exc)[:200],
                    pos_side=params.get("posSide"),
                )
                return SetLeverageResult(
                    requested=leverage,
                    accepted=0,
                    capped=False,
                    error=str(exc)[:200],
                )

        # CCXT's set_leverage response shape varies. Try to read the accepted
        # leverage from the response; default to assuming the requested value
        # was applied (since the call returned success).
        accepted = leverage
        try:
            if isinstance(response, dict):
                # Binance returns a dict with key "leverage" at the top level.
                if "leverage" in response:
                    accepted = int(float(response["leverage"]))
                # OKX wraps in "data" list of dicts with "lever" key.
                elif "data" in response and isinstance(response["data"], list) and response["data"]:
                    first = response["data"][0]
                    if isinstance(first, dict) and "lever" in first:
                        accepted = int(first["lever"])
                if accepted == 0:
                    info = response.get("info") if isinstance(response.get("info"), dict) else response
                    cross_limit = info.get("cross_leverage_limit") if isinstance(info, dict) else None
                    if cross_limit is not None and float(cross_limit) > 0:
                        accepted = int(float(cross_limit))
        except TypeError, ValueError:
            # Trust the success of the call; keep accepted = requested.
            pass

        return SetLeverageResult(
            requested=leverage,
            accepted=accepted,
            capped=accepted < leverage,
        )

    # Funding sync

    async def fetch_order_fees(
        self,
        *,
        symbol: Symbol,
        client_order_id: str,
        exchange_order_id: str | None = None,
        placed_at_ms: int | None = None,
    ) -> Money | None:
        """Sum fees from `fetch_my_trades` for trades matching this order."""
        ccxt_symbol = self._profile.to_ccxt_symbol(str(symbol))
        # 1-minute clock-skew tolerance; same hint Aster uses below.
        since = placed_at_ms - 60_000 if placed_at_ms is not None else None
        try:
            trades = await self._client.fetch_my_trades(ccxt_symbol, since=since)
        except _ccxt_business_errors() as exc:
            logger.warning(
                "fetch_order_fees_business_error",
                exchange=self._exchange.name,
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
                error=str(exc)[:200],
            )
            return None

        if not trades:
            # not zero - unknown. An empty trade list right after a fill means
            # the venue's trade indexer hasn't caught up, which is routine on
            # bybit.
            return None

        total_fee = Decimal("0")
        matched = 0
        for trade in trades:
            if not isinstance(trade, dict):
                continue
            info = trade.get("info") or {}
            # Match by exchange_order_id first (preferred - works on every
            # exchange because the field always exists in trade responses).
            # Compare as strings: Binance returns numeric orderId, OKX returns
            # string ordId, our DB stores strings.
            if exchange_order_id is not None:
                trade_exch_id = str(trade.get("order")) if trade.get("order") is not None else None
                info_order_id = info.get("orderId") or info.get("ordId")
                info_order_id_str = str(info_order_id) if info_order_id is not None else None
                if trade_exch_id != exchange_order_id and info_order_id_str != exchange_order_id:
                    continue
            else:
                # Fallback: match by client_order_id. Useful for OKX, works as
                # a safety net but won't find Binance trades.
                trade_client_id = (
                    info.get("clientOrderId") or info.get("clOrdId") or info.get("c") or trade.get("clientOrderId")
                )
                if trade_client_id != client_order_id:
                    continue
            fee = trade.get("fee") or {}
            cost = fee.get("cost")
            currency = (fee.get("currency") or "").upper()
            if cost is None:
                continue
            # Only sum fees in our settlement currency. Other-currency fees
            # (BNB discount on Binance) are rare on USDT-margined perps and we
            # ignore them in v8 - log so we know if it ever matters.
            if currency and currency != self._settlement_currency.upper():
                logger.debug(
                    "fetch_order_fees_skipping_non_settlement_currency",
                    client_order_id=client_order_id,
                    currency=currency,
                    cost=str(cost),
                )
                continue
            try:
                total_fee += Decimal(str(cost))
                matched += 1
            except TypeError, ValueError, ArithmeticError:
                continue

        if matched == 0:
            # Order id wasn't found in the trade list.
            return None
        return Money(total_fee)

    async def get_funding_payment_since(
        self,
        *,
        symbol: Symbol,
        since_exchange_order_id: str,
        position_opened_at: datetime | None = None,
    ) -> Money:
        """Cumulative funding received on `symbol` since the position opened."""
        ccxt_symbol = self._profile.to_ccxt_symbol(symbol.value)

        since_ms = 0
        if position_opened_at is not None:
            since_ms = int(position_opened_at.timestamp() * 1000)
        elif since_exchange_order_id and since_exchange_order_id.strip():
            # Legacy path: derive the lower bound from the reference order.
            # CCXT normalises timestamps to ms; venue params (bybit
            # `acknowledged=True`) come through the profile.
            try:
                ref_order = await self._client.fetch_order(
                    since_exchange_order_id,
                    ccxt_symbol,
                    params=self._profile.extra_fetch_order_params(),
                )
            except _ccxt_errors():
                # OrderNotFound / BadSymbol / retention window - can't pin a
                # start time; skip rather than over-credit.
                return Money.zero()
            except AttributeError:
                return Money.zero()
            since_ms = int(ref_order.get("timestamp") or 0) if isinstance(ref_order, dict) else 0
        if since_ms <= 0:
            return Money.zero()

        # Page through funding history. A single call caps at the exchange page
        # default (100 on binance), so long-held positions on
        # high-frequency-funding perps silently drop recent funding (see
        # _FUNDING_HISTORY_PAGE_LIMIT).
        total = Decimal(0)
        seen: set[tuple[int, object]] = set()
        cursor = since_ms
        page_limit = self._profile.funding_history_page_limit()
        earliest_seen: int | None = None
        while True:
            try:
                page = await self._profile.fetch_funding_page(
                    self._client, ccxt_symbol=ccxt_symbol, since_ms=cursor, limit=page_limit
                )
            except AttributeError:
                return Money.zero()
            if not page:
                break
            max_ts = cursor
            new_in_page = 0
            for p in page:
                if not isinstance(p, dict):
                    continue
                ts = p.get("timestamp")
                ts_i = int(ts) if ts is not None else None
                # Drop events strictly before the anchor (paging artefact on
                # venues whose `since` is inclusive).
                if ts_i is not None and ts_i < since_ms:
                    continue
                key = (ts_i if ts_i is not None else -1, p.get("id"))
                if key in seen:
                    continue
                seen.add(key)
                total += _decimal(p.get("amount"))
                new_in_page += 1
                if ts_i is not None and (earliest_seen is None or ts_i < earliest_seen):
                    earliest_seen = ts_i
                if ts_i is not None and ts_i > max_ts:
                    max_ts = ts_i
            # End on no forward progress only - deliberately not on `len(page)
            # < _FUNDING_HISTORY_PAGE_LIMIT`: venues cap a single call at their
            # own page size regardless of the requested limit (bybit: 50), so a
            # "short" page can still have a full tail behind it.
            if max_ts <= cursor or new_in_page == 0:
                break
            cursor = max_ts
        if earliest_seen is not None and len(seen) >= page_limit:
            # A full page whose oldest row is not the anchor means the venue
            # paged from the NEWEST end and there is an older tail we cannot
            # reach by advancing `since`.
            logger.warning(
                "funding_history_possibly_truncated",
                exchange=str(self.exchange),
                symbol=str(symbol),
                rows=len(seen),
                page_limit=page_limit,
                since_ms=since_ms,
                earliest_ms=earliest_seen,
            )
        # ccxt's funding `amount` sign is not uniform across venues: binance/
        # okx report it received-positive, but the bybit parser returns
        # amount=execFee (cost-signed).
        return Money(self._profile.funding_received_from_amount(total))

    # Lifecycle

    async def preload_markets(self) -> None:
        """Eagerly populate the CCXT client's market metadata cache."""
        if hasattr(self._client, "load_markets"):
            await self._client.load_markets()

    async def close(self) -> None:
        """Close underlying CCXT session."""
        if hasattr(self._client, "close"):
            await self._client.close()

    # Internal - polling

    async def _poll_until_terminal(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None,
        exchange_order_id: str | None,
        initial: OrderSnapshot,
    ) -> OrderSnapshot:
        """Poll fetch_order until terminal status or timeout. Never raises - polling is a recovery
        mechanism.
        """
        deadline = time.monotonic() + self._fill_poll_timeout_sec
        snapshot = initial
        attempts = 0

        logger.info(
            "ccxt_fill_poll_start",
            exchange=self._exchange.name,
            symbol=symbol.value,
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
            initial_status=snapshot.status.value,
        )

        while (
            _needs_fill_reconcile(snapshot) or snapshot.status is OrderStatus.NOT_FOUND
        ) and time.monotonic() < deadline:
            await asyncio.sleep(self._fill_poll_interval_sec)
            attempts += 1
            try:
                snapshot = await self.fetch_order(
                    symbol=symbol,
                    client_order_id=client_order_id,
                    exchange_order_id=exchange_order_id,
                )
            except Exception as exc:
                logger.warning(
                    "ccxt_fill_poll_error",
                    exchange=self._exchange.name,
                    symbol=symbol.value,
                    client_order_id=client_order_id,
                    attempts=attempts,
                    exc_type=type(exc).__name__,
                    error=str(exc)[:200],
                )
                return snapshot

        # Genuine non-terminal after the deadline -> still resting/partial.
        if snapshot.status in _NON_TERMINAL_STATUSES:
            logger.warning(
                "ccxt_fill_poll_timeout",
                exchange=self._exchange.name,
                symbol=symbol.value,
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
                final_status=snapshot.status.value,
                filled_qty=str(snapshot.filled_quantity.value),
                attempts=attempts,
                elapsed_sec=self._fill_poll_timeout_sec,
            )
            return snapshot

        # Terminal-FILLED but the venue never populated an average price
        # (Binance avgPrice lag on reduceOnly MARKET closes).
        if snapshot.filled_quantity.value > 0 and snapshot.fill_price is None:
            price = await self._reconcile_fill_price_from_trades(
                symbol=symbol,
                client_order_id=client_order_id,
                exchange_order_id=snapshot.exchange_order_id or exchange_order_id,
                since_ms=int(snapshot.observed_at.timestamp() * 1000),
            )
            if price is not None:
                logger.info(
                    "ccxt_fill_price_reconciled_from_trades",
                    exchange=self._exchange.name,
                    symbol=symbol.value,
                    client_order_id=client_order_id,
                    exchange_order_id=snapshot.exchange_order_id,
                    fill_price=str(price.value),
                    attempts=attempts,
                )
                snapshot = replace(snapshot, fill_price=price)
            else:
                logger.warning(
                    "ccxt_fill_price_unreconciled",
                    exchange=self._exchange.name,
                    symbol=symbol.value,
                    client_order_id=client_order_id,
                    exchange_order_id=snapshot.exchange_order_id,
                    filled_qty=str(snapshot.filled_quantity.value),
                    attempts=attempts,
                )
            return snapshot

        logger.info(
            "ccxt_fill_poll_terminal",
            exchange=self._exchange.name,
            symbol=symbol.value,
            client_order_id=client_order_id,
            final_status=snapshot.status.value,
            attempts=attempts,
        )
        return snapshot

    # Position-delta fill resolution (phemex-class venues)

    async def _signed_position(self, ccxt_symbol: str) -> tuple[Decimal, Decimal | None]:
        """(signed native size, entry price) for the symbol; (0, None) when flat."""
        rows = await self._client.fetch_positions([ccxt_symbol])
        for row in rows or []:
            contracts = Decimal(str(row.get("contracts") or 0))
            if contracts == 0:
                continue
            signed = contracts if row.get("side") == "long" else -contracts
            entry_raw = row.get("entryPrice")
            entry = Decimal(str(entry_raw)) if entry_raw else None
            return signed, entry
        return Decimal(0), None

    async def _resolve_fill_via_position_delta(
        self,
        *,
        request: OrderRequest,
        snapshot: OrderSnapshot,
        ccxt_symbol: str,
        native_qty: Decimal,
        pre_position: tuple[Decimal, Decimal | None],
        cfg: PositionFillResolution,
    ) -> OrderSnapshot:
        """Prove a MARKET fill through the position book."""
        pre_signed, pre_entry = pre_position
        expected = native_qty if request.side.value.lower() == "long" else -native_qty
        tolerance = abs(expected) * Decimal("0.000001")

        confirm_deadline = time.monotonic() + cfg.confirm_budget_sec
        post_signed: Decimal | None = None
        post_entry: Decimal | None = None
        confirmed = False
        while time.monotonic() < confirm_deadline:
            try:
                post_signed, post_entry = await self._signed_position(ccxt_symbol)
            except Exception as exc:
                logger.warning(
                    "position_fill_confirm_error",
                    exchange=self._exchange.name,
                    symbol=request.symbol.value,
                    error=str(exc)[:150],
                )
                return snapshot
            if abs((post_signed - pre_signed) - expected) <= tolerance:
                confirmed = True
                break
            await asyncio.sleep(cfg.poll_interval_sec)

        # A price-capped IOC may legitimately fill PART of its size and cancel
        # the rest: the position then moves by less than the order, in the
        # order's direction, and stays there. Only the open side is read this
        # way - a reduce-only IOC is not something the bot sends.
        delta = (post_signed - pre_signed) if post_signed is not None else Decimal(0)
        partial = (
            not confirmed
            and request.order_type is OrderType.LIMIT
            and not request.reduce_only
            and delta != 0
            and (delta > 0) == (expected > 0)
            and abs(delta) < abs(expected)
        )
        if not confirmed and not partial:
            logger.warning(
                "position_fill_confirm_timeout",
                exchange=self._exchange.name,
                symbol=request.symbol.value,
                client_order_id=request.client_order_id,
                pre_signed=str(pre_signed),
                post_signed=str(post_signed) if post_signed is not None else None,
                expected_delta=str(expected),
            )
            return snapshot
        assert post_signed is not None  # confirmed or partial implies a read

        if not request.reduce_only:
            # Open/add: derive the exact fill VWAP from the average blend. Only
            # valid when the position didn't flip sign (our flow never flips:
            # opens start flat, adds don't happen) - guard anyway.
            filled_native = abs(delta) if partial else abs(expected)
            fill_price: Decimal | None = None
            if post_entry is not None:
                if pre_signed == 0 or pre_entry is None:
                    fill_price = post_entry
                elif (pre_signed > 0) == (post_signed > 0):
                    fill_price = (post_entry * abs(post_signed) - pre_entry * abs(pre_signed)) / filled_native
            if fill_price is None:
                logger.warning(
                    "position_fill_open_price_underivable",
                    exchange=self._exchange.name,
                    symbol=request.symbol.value,
                    client_order_id=request.client_order_id,
                )
                return snapshot
            logger.info(
                "position_fill_resolved",
                exchange=self._exchange.name,
                symbol=request.symbol.value,
                client_order_id=request.client_order_id,
                side="open",
                fill_price=str(fill_price),
                native_qty=str(filled_native),
                partial=partial,
            )
            return replace(
                snapshot,
                status=OrderStatus.PARTIALLY_FILLED if partial else OrderStatus.FILLED,
                fill_price=Price(fill_price),
                filled_quantity=Quantity(filled_native),
                filled_at=datetime.now(UTC),
            )

        price_deadline = time.monotonic() + cfg.price_budget_sec
        while time.monotonic() < price_deadline:
            await asyncio.sleep(cfg.poll_interval_sec)
            fetched: OrderSnapshot | None = None
            try:
                fetched = await self.fetch_order(
                    symbol=request.symbol,
                    client_order_id=request.client_order_id,
                    exchange_order_id=snapshot.exchange_order_id,
                )
            except Exception as exc:
                logger.warning(
                    "position_fill_price_poll_error",
                    exchange=self._exchange.name,
                    symbol=request.symbol.value,
                    error=str(exc)[:150],
                )
            if fetched is None or fetched.fill_price is None or fetched.filled_quantity.value == 0:
                fetched = await self._closed_order_lookup(
                    ccxt_symbol=ccxt_symbol,
                    client_order_id=request.client_order_id,
                    exchange_order_id=snapshot.exchange_order_id,
                )
            if fetched is not None and fetched.fill_price is not None and fetched.filled_quantity.value > 0:
                logger.info(
                    "position_fill_resolved",
                    exchange=self._exchange.name,
                    symbol=request.symbol.value,
                    client_order_id=request.client_order_id,
                    side="close",
                    fill_price=str(fetched.fill_price.value),
                )
                return fetched

        logger.warning(
            "position_fill_close_price_timeout",
            exchange=self._exchange.name,
            symbol=request.symbol.value,
            client_order_id=request.client_order_id,
            budget_sec=cfg.price_budget_sec,
            hint="position went flat (fill confirmed) but the warehouse has not surfaced the price; close-retry idempotency will finalize on a later attempt",
        )
        return snapshot

    async def _closed_order_lookup(
        self,
        *,
        ccxt_symbol: str,
        client_order_id: str | None,
        exchange_order_id: str | None,
    ) -> OrderSnapshot | None:
        """Scan the closed-orders list for our order - a SEPARATE warehouse index that surfaces fills
        earlier than the by-order-id query on phemex. Never raises; None when unsupported/absent.
        """
        try:
            rows = await self._client.fetch_closed_orders(ccxt_symbol, limit=20)
        except Exception:
            return None
        if not isinstance(rows, list):
            return None
        sanitized = self._profile.sanitize_client_order_id(client_order_id) if client_order_id else None
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_client = row.get("clientOrderId")
            if (exchange_order_id and row.get("id") == exchange_order_id) or (sanitized and row_client == sanitized):
                return translate_order(
                    row,
                    exchange=self._exchange,
                    fallback_client_order_id=client_order_id,
                )
        return None

    async def _reconcile_fill_price_from_trades(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None,
        exchange_order_id: str | None,
        since_ms: int | None,
    ) -> Price | None:
        """VWAP fill price from ``fetch_my_trades`` for the order's fills."""
        ccxt_symbol = self._profile.to_ccxt_symbol(str(symbol))
        # 1-minute clock-skew tolerance, same as fetch_order_fees.
        since = since_ms - 60_000 if since_ms is not None else None
        try:
            trades = await self._client.fetch_my_trades(ccxt_symbol, since=since)
        except Exception as exc:
            logger.warning(
                "ccxt_fill_reconcile_trades_error",
                exchange=self._exchange.name,
                symbol=symbol.value,
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
                error=str(exc)[:200],
            )
            return None

        notional = Decimal("0")
        qty = Decimal("0")
        for trade in trades or []:
            if not isinstance(trade, dict):
                continue
            if not _trade_matches_order(trade, exchange_order_id=exchange_order_id, client_order_id=client_order_id):
                continue
            price = _decimal(trade.get("price"))
            amount = _decimal(trade.get("amount"))
            if price <= 0 or amount <= 0:
                continue
            notional += price * amount
            qty += amount

        if qty <= 0:
            return None
        return Price(notional / qty)

    # Internal - helpers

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
        )


def _decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal(0)


def _contract_size_for(client: Any, ccxt_symbol: str) -> Decimal:
    """Return the per-symbol contract size as a Decimal."""
    try:
        market = client.market(ccxt_symbol)
    except Exception:
        return Decimal(1)
    raw = market.get("contractSize") if isinstance(market, dict) else None
    if raw is None:
        return Decimal(1)
    try:
        return Decimal(str(raw))
    except Exception:
        return Decimal(1)
