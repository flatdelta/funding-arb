"""AsterV3Gateway - ExchangeGateway Protocol implementation for Aster."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import UTC, datetime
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
from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.aster_v3.api import AsterV3Api
from bot.infrastructure.exchanges.aster_v3.aster_translation import (
    ASTER_EXCHANGE,
    order_request_to_aster_params,
    to_aster_symbol,
    translate_aster_account_to_balance,
    translate_aster_book_ticker,
    translate_aster_order,
    translate_aster_position,
)
from bot.infrastructure.exchanges.aster_v3.client import (
    TESTNET_BASE_URL,
    AsterAPIError,
)
from bot.infrastructure.exchanges.aster_v3.signer import (
    TESTNET_CHAIN_ID,
)
from bot.infrastructure.exchanges.profile import POST_ONLY_ERROR_WOULD_CROSS


logger = structlog.get_logger("bot.gateway.aster_v3")


# "Order is not on the exchange" codes. Used by cancel_order / fetch_order to
# return NOT_FOUND snapshots rather than raising. -2011 from cancel, -2013 from
# query; semantically both mean the same thing.
_NOT_FOUND_CODES: frozenset[int] = frozenset({-2011, -2013})

# Statuses that mean "not yet settled, keep polling".
_NON_TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.OPEN,
        OrderStatus.PARTIALLY_FILLED,
    }
)


class AsterV3Gateway:
    """ExchangeGateway for Aster V3 with EIP-712 agent-wallet authentication."""

    # Per-symbol cooldown registry for "max notional" rejections.
    #
    # Aster has per-symbol position size limits (error -5018: "You've reached
    # the maximum notional value limit for this symbol").
    _notional_limit_cooldowns: dict[str, float] = {}
    _NOTIONAL_LIMIT_COOLDOWN_SEC = 3600.0  # 1 hour
    _NOTIONAL_LIMIT_ERROR_CODE = -5018

    def __init__(
        self,
        api: AsterV3Api,
        *,
        fill_poll_timeout_sec: float = 3.0,
        fill_poll_interval_sec: float = 0.2,
        symbol_filters: SymbolFiltersProvider | None = None,
    ) -> None:
        self._api = api
        # Polling knobs - overridden in tests to run sub-millisecond.
        # Production defaults chosen so 99.9% of real fills settle within
        # timeout even under adverse network conditions.
        self._fill_poll_timeout_sec = fill_poll_timeout_sec
        self._fill_poll_interval_sec = fill_poll_interval_sec
        # Optional: when wired via DI we look up tickSize/stepSize from the
        # in-memory registry that AsterSymbolFiltersLoader populates from
        # /fapi/v3/exchangeInfo. None means "skip rounding" - used by tests
        # whose request prices are already tick-aligned.
        self._symbol_filters = symbol_filters

    # Properties

    @property
    def exchange(self) -> Exchange:
        """The exchange this gateway serves. Constant for lifetime."""
        return ASTER_EXCHANGE

    # Lifecycle

    async def preload_markets(self) -> None:
        """No-op for Aster - SymbolFiltersBootstrap calls exchange_info() at startup, which warms the
        same metadata path AsterV3Api needs.
        """
        return

    async def close(self) -> None:
        """Release the underlying HTTP session. Safe to call twice."""
        await self._api._c.close()

    # Quoting

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        """Top-of-book snapshot from Aster's bookTicker endpoint."""
        raw = await self._api.book_ticker(symbol=to_aster_symbol(symbol))
        return translate_aster_book_ticker(raw)

    # Trading

    async def place_order(self, request: OrderRequest) -> OrderResult:
        """Submit an order. For MARKET orders, forces synchronous-fill response and polls for terminal
        status if the response still indicates pending - see module docstring for rationale.
        """
        # Cheap fast-path rejection if this symbol is in cooldown after a
        # recent -5018. Saves the round-trip + auto-rollback cost.
        symbol_str = request.symbol.value
        if not request.reduce_only:
            cooldown_until = self._notional_limit_cooldowns.get(symbol_str)
            if cooldown_until is not None:
                now = time.monotonic()
                if now < cooldown_until:
                    logger.info(
                        "aster_skip_in_cooldown",
                        symbol=symbol_str,
                        reason="max_notional_limit",
                        seconds_remaining=int(cooldown_until - now),
                    )
                    return _rejected_result(request)
                # Cooldown expired -- clear the entry. Retry will either
                # succeed or restart the cooldown via the catch below.
                del self._notional_limit_cooldowns[symbol_str]

        # Aster does not enforce reduceOnly the way Binance does: a reduce_only
        # order whose quantity exceeds the live position (or is sent against a
        # flat position) is executed as NEW exposure instead of being
        # clamped/rejected.
        if request.reduce_only:
            guarded = await self._guard_reduce_only(request)
            if guarded is None:
                return _rejected_result(request)
            request = guarded

        # Round LIMIT price to the venue's tickSize. Aster rejects sub-tick
        # prices with -1111 "Precision over maximum"; the maker policy's `ask *
        # (1 - bps/10000)` math produces unaligned decimals.
        request = self._round_limit_price(request)

        params = order_request_to_aster_params(request)

        if request.client_order_id:
            params["client_order_id"] = request.client_order_id

        # Force synchronous fill for MARKET - Aster's default ACK would return
        # status=NEW before settlement, breaking downstream status
        # classification. Verified by smoke_aster_fill_sync.py.
        if request.is_immediate:
            params["new_order_resp_type"] = "RESULT"

        try:
            raw = await self._api.new_order(**params)
        except AsterAPIError as exc:
            # Classify post-only-cross rejection separately. Aster forks
            # Binance's error shape, so the AsterProfile's default
            # `classify_post_only_error` matches code -2010 / "would
            # immediately match and take".
            from bot.infrastructure.exchanges.profiles import profile_for

            aster_profile = profile_for(ASTER_EXCHANGE)
            reject_reason = (
                OrderRejectReason.WOULD_CROSS
                if aster_profile.classify_post_only_error(exc) == POST_ONLY_ERROR_WOULD_CROSS
                else None
            )
            logger.warning(
                "aster_place_rejected",
                exchange=ASTER_EXCHANGE.name,
                symbol=request.symbol.value,
                client_order_id=request.client_order_id,
                code=exc.code,
                message=str(exc)[:300],
                reject_reason=str(reject_reason.value) if reject_reason else None,
            )
            # Register cooldown if this is a max-notional rejection. The
            # exchange-level cap won't change for at least an hour (and usually
            # until we close other positions on the symbol), so retrying every
            # scan tick is pure cost.
            if exc.code == self._NOTIONAL_LIMIT_ERROR_CODE:
                self._notional_limit_cooldowns[symbol_str] = time.monotonic() + self._NOTIONAL_LIMIT_COOLDOWN_SEC
                logger.info(
                    "aster_notional_limit_cooldown_set",
                    symbol=symbol_str,
                    cooldown_sec=int(self._NOTIONAL_LIMIT_COOLDOWN_SEC),
                )
            return _rejected_result(request, reject_reason=reject_reason)

        snapshot = translate_aster_order(
            raw,
            fallback_client_order_id=request.client_order_id,
        )

        # Safety net: if RESULT didn't give us a terminal status for a MARKET
        # order (partial fill, exchange delay, param ignored), poll query_order
        # until we see FILLED/CANCELLED/NOT_FOUND or timeout. This must not
        # raise - we'd rather return the last known snapshot and let the
        # use-case decide than cascade failures.
        if request.is_immediate and snapshot.status in _NON_TERMINAL_STATUSES:
            snapshot = await self._poll_until_terminal(
                symbol=request.symbol,
                client_order_id=request.client_order_id,
                exchange_order_id=snapshot.exchange_order_id,
                initial=snapshot,
            )

        # An IOC that filled part of its size reports EXPIRED with executedQty
        # > 0 - at place time that is a terminal partial the use case must
        # hedge, not a cancelled order.
        status = snapshot.status
        if request.is_immediate and status is OrderStatus.CANCELLED and snapshot.filled_quantity.value > 0:
            status = OrderStatus.PARTIALLY_FILLED

        return OrderResult(
            request=request,
            status=status,
            fill_price=snapshot.fill_price,
            filled_quantity=snapshot.filled_quantity,
            fees_paid=snapshot.fees_paid,
            exchange_order_id=snapshot.exchange_order_id,
            filled_at=snapshot.filled_at,
        )

    async def _guard_reduce_only(self, request: OrderRequest) -> OrderRequest | None:
        """Clamp a reduce_only order to the live position, or signal 'flat'."""
        aster_symbol = to_aster_symbol(request.symbol)
        try:
            rows = await self._api.position_risk(aster_symbol)
        except Exception as exc:
            logger.warning(
                "aster_reduce_only_guard_fetch_failed",
                symbol=request.symbol.value,
                error=str(exc)[:200],
            )
            return request

        amt = Decimal(0)
        for row in rows:
            if str(row.get("symbol")) == aster_symbol:
                amt = Decimal(str(row.get("positionAmt", "0")))
                break

        # A SHORT (sell) reduces a long (amt > 0); a LONG (buy) reduces a short
        # (amt < 0). Only the same-direction magnitude is reducible - clamp the
        # opposite/flat case to zero.
        signed_position = amt if request.side is Side.SHORT else -amt
        reducible = max(signed_position, Decimal(0))

        if reducible <= 0:
            logger.info(
                "aster_reduce_only_skip_flat",
                symbol=request.symbol.value,
                order_side=request.side.value,
                position_amt=str(amt),
                requested_qty=str(request.quantity.value),
            )
            return None

        if request.quantity.value > reducible:
            logger.info(
                "aster_reduce_only_clamp",
                symbol=request.symbol.value,
                order_side=request.side.value,
                position_amt=str(amt),
                requested_qty=str(request.quantity.value),
                clamped_qty=str(reducible),
            )
            return replace(request, quantity=Quantity(reducible))

        return request

    async def cancel_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        """Cancel a resting order. See module docstring for NOT_FOUND semantics."""
        if not client_order_id and not exchange_order_id:
            raise ValueError(
                "cancel_order requires either client_order_id or exchange_order_id",
            )

        api_kwargs: dict[str, Any] = {"symbol": to_aster_symbol(symbol)}
        if exchange_order_id:
            api_kwargs["order_id"] = int(exchange_order_id)
        else:
            api_kwargs["client_order_id"] = client_order_id

        try:
            raw = await self._api.cancel_order(**api_kwargs)
        except AsterAPIError as exc:
            if exc.code in _NOT_FOUND_CODES:
                return _not_found_snapshot(
                    symbol=symbol,
                    client_order_id=client_order_id,
                    exchange_order_id=exchange_order_id,
                )
            raise

        return translate_aster_order(
            raw,
            fallback_client_order_id=client_order_id,
        )

    # Queries

    async def fetch_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        """Current state of a specific order."""
        if not client_order_id and not exchange_order_id:
            raise ValueError(
                "fetch_order requires either client_order_id or exchange_order_id",
            )

        api_kwargs: dict[str, Any] = {"symbol": to_aster_symbol(symbol)}
        if exchange_order_id:
            api_kwargs["order_id"] = int(exchange_order_id)
        else:
            api_kwargs["client_order_id"] = client_order_id

        try:
            raw = await self._api.query_order(**api_kwargs)
        except AsterAPIError as exc:
            if exc.code in _NOT_FOUND_CODES:
                return _not_found_snapshot(
                    symbol=symbol,
                    client_order_id=client_order_id,
                    exchange_order_id=exchange_order_id,
                )
            raise

        return translate_aster_order(
            raw,
            fallback_client_order_id=client_order_id,
        )

    async def fetch_positions(self) -> list[ExchangePosition]:
        """All non-flat open positions on Aster for the configured account."""
        raw_rows = await self._api.position_risk()
        return [translate_aster_position(row) for row in raw_rows if Decimal(str(row.get("positionAmt", "0"))) != 0]

    async def fetch_balance(self) -> Balance:
        """Account balance with margin semantics from /fapi/v3/account."""
        raw = await self._api.account_info()
        return translate_aster_account_to_balance(raw)

    # Configuration

    async def set_leverage(
        self,
        *,
        symbol: Symbol,
        leverage: int,
        margin_mode: str = "cross",
    ) -> SetLeverageResult:
        """Set leverage and margin mode via Aster's V3 endpoints."""
        aster_symbol = to_aster_symbol(symbol)

        # Step 1: margin mode. Aster expects 'CROSSED' or 'ISOLATED'.
        target_margin_type = "CROSSED" if margin_mode.lower() == "cross" else "ISOLATED"
        try:
            await self._api.change_margin_type(aster_symbol, target_margin_type)
        except AsterAPIError as exc:
            # Aster -4046: "No need to change margin type" - already correct.
            # Treat as success rather than error.
            if exc.code == -4046 or "no need to change" in str(exc).lower():
                pass
            else:
                logger.warning(
                    "aster_set_margin_type_rejected",
                    exchange=ASTER_EXCHANGE.name,
                    symbol=str(symbol),
                    requested_mode=margin_mode,
                    code=exc.code,
                    error=str(exc)[:200],
                )
                return SetLeverageResult(
                    requested=leverage,
                    accepted=0,
                    capped=False,
                    error=f"set_margin_type failed: {exc!s}"[:200],
                )

        # Step 2: leverage. POST /fapi/v3/leverage returns a dict with keys
        # leverage, maxNotionalValue, and symbol on success.
        try:
            response = await self._api.change_leverage(aster_symbol, leverage)
        except AsterAPIError as exc:
            logger.warning(
                "aster_set_leverage_rejected",
                exchange=ASTER_EXCHANGE.name,
                symbol=str(symbol),
                requested=leverage,
                code=exc.code,
                error=str(exc)[:200],
            )
            return SetLeverageResult(
                requested=leverage,
                accepted=0,
                capped=False,
                error=str(exc)[:200],
            )

        # Parse accepted leverage from the response. Defensive: Aster can omit
        # the field on some edge cases - fall back to trusting the request was
        # applied.
        accepted = leverage
        try:
            if isinstance(response, dict) and "leverage" in response:
                accepted = int(response["leverage"])
        except TypeError, ValueError:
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
        """Sum commissions across trades matching the order."""
        if not client_order_id or not client_order_id.strip():
            return None

        aster_symbol = to_aster_symbol(symbol)

        # Resolve exchange_order_id only when caller didn't provide it.
        resolved_exch_id: str | None = exchange_order_id
        if resolved_exch_id is None:
            try:
                order_info = await self._api.query_order(
                    symbol=aster_symbol,
                    client_order_id=client_order_id,
                )
            except AsterAPIError as exc:
                if exc.code in _NOT_FOUND_CODES:
                    logger.warning(
                        "fetch_order_fees_order_not_found",
                        exchange=ASTER_EXCHANGE.name,
                        client_order_id=client_order_id,
                    )
                    return None
                logger.warning(
                    "fetch_order_fees_query_order_failed",
                    exchange=ASTER_EXCHANGE.name,
                    client_order_id=client_order_id,
                    code=exc.code,
                    error=str(exc)[:200],
                )
                return None
            raw_id = order_info.get("orderId")
            if raw_id is None:
                return None
            resolved_exch_id = str(raw_id)

        # Step 2: fetch trades within the order's time window. 1 minute back
        # for clock-skew tolerance.
        start_time = (placed_at_ms - 60_000) if placed_at_ms is not None else None
        try:
            trades = await self._api.user_trades(
                symbol=aster_symbol,
                start_time=start_time,
                limit=500,
            )
        except AsterAPIError as exc:
            logger.warning(
                "fetch_order_fees_user_trades_failed",
                exchange=ASTER_EXCHANGE.name,
                client_order_id=client_order_id,
                exchange_order_id=resolved_exch_id,
                code=exc.code,
                error=str(exc)[:200],
            )
            return None

        if not trades:
            # not zero - unknown; see the same guard in CcxtLiveGateway. A zero
            # here reads as "the exchange says it was free" and permanently
            # locks the order out of fee reconciliation.
            return None

        total_fee = Decimal("0")
        matched = 0
        for trade in trades:
            # Aster's orderId is numeric; resolved_exch_id is str - compare as
            # strings.
            if str(trade.get("orderId")) != str(resolved_exch_id):
                continue
            commission_raw = trade.get("commission")
            commission_asset = (trade.get("commissionAsset") or "").upper()
            if commission_raw is None:
                continue
            if commission_asset and commission_asset != "USDT":
                # Skip non-USDT fees; rare on Aster for USDT-margined perps.
                # Logged so any future occurrence is visible.
                logger.debug(
                    "fetch_order_fees_non_usdt_commission",
                    client_order_id=client_order_id,
                    asset=commission_asset,
                    amount=str(commission_raw),
                )
                continue
            try:
                total_fee += Decimal(str(commission_raw))
                matched += 1
            except TypeError, ValueError, ArithmeticError:
                continue

        if matched == 0:
            # No trades matched this exchange_order_id within the window.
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
        start_time_ms = 0
        if position_opened_at is not None:
            start_time_ms = int(position_opened_at.timestamp() * 1000)
        elif since_exchange_order_id and since_exchange_order_id.strip():
            # Legacy path: derive the lower bound from the reference order.
            try:
                ref_order = await self._api.query_order(
                    symbol=to_aster_symbol(symbol),
                    order_id=int(since_exchange_order_id),
                )
            except ValueError, TypeError:
                # Non-numeric id (malformed legacy DB row) - fail safe.
                return Money.zero()
            except AsterAPIError as exc:
                if exc.code in _NOT_FOUND_CODES:
                    return Money.zero()
                raise
            start_time_ms = int(
                ref_order.get("time") or ref_order.get("updateTime") or 0,
            )
        if start_time_ms == 0:
            return Money.zero()

        income_rows = await self._api.income_history(
            symbol=to_aster_symbol(symbol),
            income_type="FUNDING_FEE",
            start_time=start_time_ms,
            limit=1000,
        )
        total = Decimal(0)
        for row in income_rows:
            total += Decimal(str(row.get("income", "0")))
        return Money(total)

    # Internal - precision

    def _round_limit_price(self, request: OrderRequest) -> OrderRequest:
        """Round LIMIT price to symbol tickSize (no-op for MARKET)."""
        if request.order_type is not OrderType.LIMIT or request.limit_price is None:
            return request
        if self._symbol_filters is None:
            return request
        filters = self._symbol_filters.get(ASTER_EXCHANGE, request.symbol)
        if filters is None or filters.price_tick <= 0:
            return request
        raw = request.limit_price.value
        rounded = filters.round_price_down(raw) if request.side is Side.LONG else filters.round_price_up(raw)
        if rounded == raw:
            return request
        logger.info(
            "aster_price_precision_applied",
            symbol=request.symbol.value,
            side=request.side.value,
            raw=str(raw),
            rounded=str(rounded),
            tick=str(filters.price_tick),
        )
        return replace(request, limit_price=Price(rounded))

    # Internal - polling

    async def _poll_until_terminal(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None,
        exchange_order_id: str | None,
        initial: OrderSnapshot,
    ) -> OrderSnapshot:
        """Poll fetch_order until status becomes terminal or timeout expires."""
        deadline = time.monotonic() + self._fill_poll_timeout_sec
        snapshot = initial
        attempts = 0

        logger.info(
            "aster_fill_poll_start",
            symbol=symbol.value,
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
            initial_status=snapshot.status.value,
        )

        while snapshot.status in _NON_TERMINAL_STATUSES and time.monotonic() < deadline:
            await asyncio.sleep(self._fill_poll_interval_sec)
            attempts += 1
            try:
                snapshot = await self.fetch_order(
                    symbol=symbol,
                    client_order_id=client_order_id,
                    exchange_order_id=exchange_order_id,
                )
            except Exception as exc:
                # Transport / auth error during poll. Don't raise - caller gets
                # the last-known snapshot, which is still OPEN.
                logger.warning(
                    "aster_fill_poll_error",
                    symbol=symbol.value,
                    client_order_id=client_order_id,
                    attempts=attempts,
                    exc_type=type(exc).__name__,
                    error=str(exc)[:200],
                )
                return snapshot

        if snapshot.status in _NON_TERMINAL_STATUSES:
            logger.warning(
                "aster_fill_poll_timeout",
                symbol=symbol.value,
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
                final_status=snapshot.status.value,
                filled_qty=str(snapshot.filled_quantity.value),
                attempts=attempts,
                elapsed_sec=self._fill_poll_timeout_sec,
            )
        else:
            logger.info(
                "aster_fill_poll_terminal",
                symbol=symbol.value,
                client_order_id=client_order_id,
                final_status=snapshot.status.value,
                attempts=attempts,
            )

        return snapshot


# Helpers


def _rejected_result(
    request: OrderRequest,
    *,
    reject_reason: OrderRejectReason | None = None,
) -> OrderResult:
    """Build an OrderResult for a business-level rejection."""
    return OrderResult(
        request=request,
        status=OrderStatus.REJECTED,
        fill_price=None,
        filled_quantity=Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        exchange_order_id=None,
        filled_at=None,
        reject_reason=reject_reason,
    )


def _not_found_snapshot(
    *,
    symbol: Symbol,
    client_order_id: str | None,
    exchange_order_id: str | None,
) -> OrderSnapshot:
    """Build an OrderSnapshot for cancel/fetch when Aster says unknown order."""
    return OrderSnapshot(
        client_order_id=client_order_id or "",
        exchange_order_id=exchange_order_id,
        exchange=ASTER_EXCHANGE,
        symbol=symbol,
        status=OrderStatus.NOT_FOUND,
        fill_price=None,
        filled_quantity=Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        filled_at=None,
        observed_at=datetime.now(tz=UTC),
    )


# DI factory


def build_aster_v3_gateway(
    *,
    user_address: str,
    signer_address: str,
    private_key: str,
    base_url: str = TESTNET_BASE_URL,
    chain_id: int = TESTNET_CHAIN_ID,
) -> AsterV3Gateway:
    """Assemble signer -> client -> api -> gateway."""
    # Local import avoids circular dependency: builders.py imports from this
    # module (AsterV3Gateway), so we cannot put a top-level import.
    from bot.infrastructure.exchanges.aster_v3.builders import (
        build_aster_v3_api,
        wrap_aster_v3_api_in_gateway,
    )

    api = build_aster_v3_api(
        user_address=user_address,
        signer_address=signer_address,
        private_key=private_key,  # pragma: allowlist secret
        base_url=base_url,
        chain_id=chain_id,
    )
    return wrap_aster_v3_api_in_gateway(api)
