"""EdgexGateway - ExchangeGateway implementation for edgeX v2 perps."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

import structlog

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
from bot.domain.value_objects.money import Money, Quantity
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.exchanges.edgex.translation import (
    EDGEX_EXCHANGE,
    dec,
    first_present,
    sum_funding_rows,
    to_edgex_contract_name,
    translate_account_asset,
    translate_depth_row,
    translate_order_row,
    translate_position_rows,
)


logger = structlog.get_logger("bot.gateway.edgex")


class EdgexContractNotFoundError(Exception):
    """Requested symbol has no active edgeX v2 contract."""


class EdgexGateway:
    """ExchangeGateway for edgeX v2 via the official SDK client."""

    def __init__(
        self,
        sdk: Any,
        *,
        fill_poll_timeout_sec: float = 10.0,
        fill_poll_interval_sec: float = 0.25,
    ) -> None:
        self._sdk = sdk
        self._fill_poll_timeout_sec = fill_poll_timeout_sec
        self._fill_poll_interval_sec = fill_poll_interval_sec
        # contractId -> contractName.
        self._contract_names_by_id: dict[str, str] = {}
        # contractName -> {"contract_id": str, "tick_size": Decimal, "step_size": Decimal}
        self._contracts: dict[str, dict[str, Any]] = {}

    # Properties

    @property
    def exchange(self) -> Exchange:
        return EDGEX_EXCHANGE

    # Lifecycle

    async def preload_markets(self) -> None:
        """Warm the contractId cache so the hot path skips the metadata trip."""
        await self._ensure_contracts()

    async def close(self) -> None:
        await self._sdk.close()

    async def _ensure_contracts(self) -> None:
        if self._contracts:
            return
        meta = await self._sdk.get_metadata()
        data = meta.get("data", {}) if isinstance(meta, dict) else {}
        for contract in data.get("contractList", []) or []:
            if not isinstance(contract, dict):
                continue
            # Tokenized-equity perps (isStock) never enter the contract cache -
            # the gateway refuses them at symbol resolution, same policy as the
            # v1 client/daemon.
            if contract.get("isStock"):
                continue
            name = str(contract.get("contractName") or "")
            cid = str(contract.get("contractId") or "")
            if not name or not cid:
                continue
            self._contract_names_by_id[cid] = name
            self._contracts[name] = {
                "contract_id": cid,
                "tick_size": dec(contract.get("tickSize"), Decimal("0.01")) or Decimal("0.01"),
                "step_size": dec(contract.get("stepSize"), Decimal("0.001")) or Decimal("0.001"),
            }
        if not self._contracts:
            raise RuntimeError("edgex metadata returned no contracts - venue unreachable or schema drift")

    async def _contract_id(self, symbol: Symbol) -> str:
        await self._ensure_contracts()
        name = to_edgex_contract_name(symbol.value)
        entry = self._contracts.get(name)
        if entry is None:
            raise EdgexContractNotFoundError(f"edgex has no contract {name!r} for {symbol.value}")
        return str(entry["contract_id"])

    # Quoting

    async def get_quote(self, symbol: Symbol) -> MarketQuote:
        from edgex_sdk.quote.client import GetOrderBookDepthParams

        cid = await self._contract_id(symbol)
        # edgeX getDepth accepts only levels 15 and 200 - 15 covers top-of-book
        # with plenty of margin.
        raw = await self._sdk.quote.get_order_book_depth(GetOrderBookDepthParams(contract_id=cid, limit=15))
        rows = raw.get("data") or []
        if not rows:
            raise ValueError(f"edgex depth empty for {symbol.value}")
        return translate_depth_row(rows[0], symbol=symbol)

    # Trading

    async def _contract_entry(self, symbol: Symbol) -> dict:
        """Contract row incl. the two increments the venue enforces."""
        await self._ensure_contracts()
        name = to_edgex_contract_name(symbol.value)
        entry = self._contracts.get(name)
        if entry is None:
            raise EdgexContractNotFoundError(f"edgex has no contract for {symbol.value} (looked up {name})")
        return entry

    async def place_order(self, request: OrderRequest) -> OrderResult:
        from edgex_sdk import CreateOrderParams, OrderSide
        from edgex_sdk.order.types import OrderType as EdgexOrderType
        from edgex_sdk.order.types import TimeInForce

        try:
            entry = await self._contract_entry(request.symbol)
        except EdgexContractNotFoundError as exc:
            logger.warning("edgex_place_unknown_contract", symbol=request.symbol.value, error=str(exc))
            return _rejected_result(request, reason=str(exc))
        cid = entry["contract_id"]

        side = OrderSide.BUY if request.side.value.lower() == "long" else OrderSide.SELL

        if request.order_type is OrderType.MARKET:
            edgex_type = EdgexOrderType.MARKET
            price = "0"
            tif = TimeInForce.IMMEDIATE_OR_CANCEL.value
        else:
            assert request.limit_price is not None  # DTO __post_init__ guards
            edgex_type = EdgexOrderType.LIMIT
            price = format(
                _to_tick(request.limit_price.value, entry["tick_size"], side_is_buy=side is OrderSide.BUY), "f"
            )
            # Post-only maps to edgeX POST_ONLY TIF; plain limits keep GTC
            # unless the caller asked for IOC/FOK.
            if request.post_only:
                tif = TimeInForce.POST_ONLY.value
            elif request.time_in_force.value in ("IOC", "FOK"):
                tif = TimeInForce.IMMEDIATE_OR_CANCEL.value
            else:
                tif = TimeInForce.GOOD_TIL_CANCEL.value

        params = CreateOrderParams(
            contract_id=cid,
            price=price,
            size=format(_to_step(request.quantity.abs, entry["step_size"]), "f"),
            type=edgex_type,
            side=side,
            time_in_force=tif,
            client_order_id=request.client_order_id or "",
            reduce_only=request.reduce_only,
        )

        try:
            raw = await self._sdk.create_order(params)
        except Exception as exc:
            if _is_transport_error(exc):
                raise
            logger.warning(
                "edgex_place_rejected",
                symbol=request.symbol.value,
                client_order_id=request.client_order_id,
                error=str(exc)[:300],
            )
            return _rejected_result(request, reason=str(exc)[:200])

        order_id = _extract_order_id(raw)
        snapshot = await self._poll_until_terminal(
            symbol=request.symbol,
            client_order_id=request.client_order_id,
            exchange_order_id=order_id,
        )
        return _result_from_snapshot(request, snapshot, exchange_order_id=order_id)

    async def cancel_order(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
    ) -> OrderSnapshot:
        from edgex_sdk import CancelOrderParams

        if not client_order_id and not exchange_order_id:
            raise ValueError("cancel_order requires either client_order_id or exchange_order_id")

        params = (
            CancelOrderParams(order_id=exchange_order_id)
            if exchange_order_id
            else CancelOrderParams(client_order_id=client_order_id)
        )
        try:
            await self._sdk.cancel_order(params)
        except Exception as exc:
            if _is_transport_error(exc):
                raise
            logger.info(
                "edgex_cancel_nonfatal",
                symbol=symbol.value,
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
                error=str(exc)[:200],
            )
        # Cancel endpoints return per-id result maps; the authoritative
        # post-cancel state (CANCELLED vs FILLED-before-cancel vs unknown)
        # comes from a follow-up fetch - same shape as the ccxt path.
        return await self.fetch_order(
            symbol=symbol,
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
        )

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

        try:
            if exchange_order_id:
                raw = await self._sdk.order.get_orders_by_id([str(exchange_order_id)])
            else:
                assert client_order_id is not None
                raw = await self._sdk.order.get_orders_by_client_order_id([client_order_id])
        except Exception as exc:
            if _is_transport_error(exc):
                raise
            logger.warning(
                "edgex_fetch_order_failed",
                symbol=symbol.value,
                client_order_id=client_order_id,
                error=str(exc)[:200],
            )
            return _not_found_snapshot(
                symbol=symbol, client_order_id=client_order_id, exchange_order_id=exchange_order_id
            )

        rows = raw.get("data") or []
        if not rows:
            return _not_found_snapshot(
                symbol=symbol, client_order_id=client_order_id, exchange_order_id=exchange_order_id
            )
        return translate_order_row(rows[0], symbol=symbol, fallback_client_order_id=client_order_id)

    async def fetch_positions(self) -> list[ExchangePosition]:
        raw = await self._sdk.get_account_positions()
        data = raw.get("data") if isinstance(raw, dict) else None
        rows: list[dict[str, Any]]
        if isinstance(data, dict):
            rows = data.get("positionList") or data.get("positions") or []
        elif isinstance(data, list):
            rows = data
        else:
            rows = []
        await self._ensure_contracts()
        return translate_position_rows([self._enrich_position_row(row) for row in rows])

    def _enrich_position_row(self, row: Any) -> Any:
        """Add the two fields the venue omits from position rows."""
        if not isinstance(row, dict):
            return row
        enriched = dict(row)
        name = self._contract_names_by_id.get(str(row.get("contractId") or ""))
        if name:
            enriched.setdefault("contractName", name)
        size = dec(row.get("openSize"), Decimal(0)) or Decimal(0)
        value = dec(row.get("openValue"), Decimal(0)) or Decimal(0)
        if size != 0 and value != 0 and not row.get("avgEntryPrice"):
            # Entry price is implied: notional / size, both signed the same
            # way, so the quotient is positive for longs and shorts alike.
            enriched["avgEntryPrice"] = format(abs(value / size), "f")
        return enriched

    async def fetch_balance(self) -> Balance:
        raw = await self._sdk.get_account_asset()
        data = raw.get("data") if isinstance(raw, dict) else None
        return translate_account_asset(data if isinstance(data, dict) else {})

    # Configuration

    async def set_leverage(
        self,
        *,
        symbol: Symbol,
        leverage: int,
        margin_mode: str = "cross",
    ) -> SetLeverageResult:
        try:
            cid = await self._contract_id(symbol)
        except EdgexContractNotFoundError as exc:
            return SetLeverageResult(requested=leverage, accepted=0, capped=False, error=str(exc)[:200])

        try:
            await self._sdk.account.update_leverage_setting(cid, str(leverage))
        except Exception as exc:
            if _is_transport_error(exc):
                raise
            if _is_idempotent_noop(exc):
                logger.info("edgex_leverage_already_set", symbol=symbol.value, requested=leverage)
            else:
                logger.warning(
                    "edgex_set_leverage_rejected",
                    symbol=symbol.value,
                    requested=leverage,
                    error=str(exc)[:200],
                )
                return SetLeverageResult(requested=leverage, accepted=0, capped=False, error=str(exc)[:200])

        # Margin mode is a separate signed call; cross is the venue default.
        # Reject = fail the setup (same contract as the ccxt path: opening with
        # unknown margin state is worse than not opening).
        if margin_mode.lower() == "isolated":
            from edgex_sdk import SetMarginModeParams

            try:
                await self._sdk.set_margin_mode(SetMarginModeParams(contract_id=cid, margin_mode="ISOLATED"))
            except Exception as exc:
                if _is_transport_error(exc):
                    raise
                if not _is_idempotent_noop(exc):
                    return SetLeverageResult(
                        requested=leverage,
                        accepted=0,
                        capped=False,
                        error=f"set_margin_mode failed: {exc!s}"[:200],
                    )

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
        """Cumulative fees from the order row itself (cumFillFee is authoritative on edgeX order
        objects; fills-page pagination is not needed for single orders).
        """
        if not client_order_id or not client_order_id.strip():
            return None
        snapshot = await self.fetch_order(
            symbol=symbol, client_order_id=client_order_id, exchange_order_id=exchange_order_id
        )
        if snapshot.status is OrderStatus.NOT_FOUND:
            return None
        return snapshot.fees_paid

    async def get_funding_payment_since(
        self,
        *,
        symbol: Symbol,
        since_exchange_order_id: str,
        position_opened_at: datetime | None = None,
    ) -> Money:
        from edgex_sdk import GetPositionTransactionPageParams

        if position_opened_at is None:
            # No reliable lower bound: refuse to sum an unbounded window rather
            # than over-credit (protocol contract for new gateways).
            return Money.zero()

        cid = await self._contract_id(symbol)
        start_ms = int(position_opened_at.timestamp() * 1000) - 60_000

        total = Decimal(0)
        offset = ""
        for _page in range(40):
            params = GetPositionTransactionPageParams(
                size="100",
                offset_data=offset,
                filter_contract_id_list=[cid],
                filter_type_list=["SETTLE_FUNDING_FEE"],
                filter_start_created_time_inclusive=start_ms,
            )
            raw = await self._sdk.account.get_position_transaction_page(params)
            data = raw.get("data") if isinstance(raw, dict) else None
            rows = (data or {}).get("dataList") if isinstance(data, dict) else None
            if rows is None and isinstance(data, list):
                rows = data
            rows = rows or []
            total += sum_funding_rows(rows)
            offset = str((data or {}).get("nextPageOffsetData") or "") if isinstance(data, dict) else ""
            if not offset:
                break
        return Money(total)

    # Internals

    async def _poll_until_terminal(
        self,
        *,
        symbol: Symbol,
        client_order_id: str | None,
        exchange_order_id: str | None,
    ) -> OrderSnapshot:
        """Fill-poll: edgeX confirms orders synchronously but fills land via the matching engine a beat
        later. NOT_FOUND right after create is transient (index lag) - keep polling to the deadline,
        same as the kucoin 404-window fix.
        """
        deadline = time.monotonic() + self._fill_poll_timeout_sec
        snapshot = await self.fetch_order(
            symbol=symbol, client_order_id=client_order_id, exchange_order_id=exchange_order_id
        )
        while (
            snapshot.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED, OrderStatus.NOT_FOUND)
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(self._fill_poll_interval_sec)
            snapshot = await self.fetch_order(
                symbol=symbol, client_order_id=client_order_id, exchange_order_id=exchange_order_id
            )
        return snapshot


# Helpers


def _is_transport_error(exc: Exception) -> bool:
    """aiohttp/asyncio-level failures must propagate to the retry layer; ValueError-wrapped venue
    business rejections must not.
    """
    import aiohttp

    return isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, OSError))


_IDEMPOTENT_NOOP_PHRASES = (
    "not modified",
    "no change",
    "no need to change",
    "already",
    "same value",
)


def _is_idempotent_noop(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(phrase in msg for phrase in _IDEMPOTENT_NOOP_PHRASES)


def _extract_order_id(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return None
    data = raw.get("data")
    if isinstance(data, dict):
        oid = first_present(data, "orderId", "id")
        if oid is not None:
            return str(oid)
    if isinstance(data, str) and data:
        return data
    return None


def _not_found_snapshot(
    *, symbol: Symbol, client_order_id: str | None, exchange_order_id: str | None
) -> OrderSnapshot:
    return OrderSnapshot(
        client_order_id=client_order_id or "",
        exchange_order_id=exchange_order_id,
        exchange=EDGEX_EXCHANGE,
        symbol=symbol,
        status=OrderStatus.NOT_FOUND,
        fill_price=None,
        filled_quantity=Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        filled_at=None,
        observed_at=datetime.now(UTC),
    )


def _to_tick(price: Decimal, tick: Decimal, *, side_is_buy: bool) -> Decimal:
    """Snap a price onto the venue's tick grid, away from crossing."""
    if tick <= 0:  # pragma: no cover - metadata always carries a positive tick
        return price
    steps = price / tick
    snapped = (steps.to_integral_value(rounding=ROUND_DOWN if side_is_buy else ROUND_UP)) * tick
    return snapped.normalize()


def _to_step(quantity: Decimal, step: Decimal) -> Decimal:
    """Snap size DOWN onto the venue's size grid - never buy more than asked."""
    if step <= 0:  # pragma: no cover - metadata always carries a positive step
        return quantity.normalize()
    return ((quantity / step).to_integral_value(rounding=ROUND_DOWN) * step).normalize()


def _rejected_result(request: OrderRequest, *, reason: str | None = None) -> OrderResult:
    return OrderResult(
        request=request,
        status=OrderStatus.REJECTED,
        fill_price=None,
        filled_quantity=Quantity(Decimal(0)),
        fees_paid=Money.zero(),
        exchange_order_id=None,
        filled_at=None,
    )


def _result_from_snapshot(
    request: OrderRequest, snapshot: OrderSnapshot, *, exchange_order_id: str | None
) -> OrderResult:
    status = snapshot.status
    # A MARKET order still unresolved at deadline maps to PARTIALLY_FILLED if
    # anything filled, else FAILED-equivalent REJECTED is wrong - keep OPEN-ish
    # orders as PARTIALLY_FILLED only when they have fills; an untouched
    # resting LIMIT reports OPEN via snapshot status upstream.
    if status is OrderStatus.NOT_FOUND:
        # Confirmed-submitted (we have an id) but invisible at deadline:
        # surface FAILED so the reconciler picks it up by client id.
        status = OrderStatus.FAILED
    elif request.is_immediate and status is OrderStatus.CANCELLED and snapshot.filled_quantity.value > 0:
        # An IOC that took part of its size and let the rest go.
        # `translate_order_status` keeps the venue's own word - CANCELLED -
        # because that is what a later fetch_order observes; at PLACE time the
        # remainder is never coming, so this is a terminal partial the use case
        # must hedge.
        status = OrderStatus.PARTIALLY_FILLED
    return OrderResult(
        request=request,
        status=status,
        fill_price=snapshot.fill_price,
        filled_quantity=snapshot.filled_quantity,
        fees_paid=snapshot.fees_paid,
        exchange_order_id=snapshot.exchange_order_id or exchange_order_id,
        filled_at=snapshot.filled_at,
    )
