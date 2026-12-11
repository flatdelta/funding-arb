"""High-level Aster V3 futures API - one Python method per HTTP endpoint."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, cast

from bot.infrastructure.exchanges.aster_v3.client import AsterV3Client


# Enums (string constants matching Aster's values exactly)
# Aster expects uppercase strings for these. Using constants here (rather than
# Python enums) because CCXT and the rest of the bot use strings, and
# conversion in both directions is noise.

SIDE_BUY = "BUY"
SIDE_SELL = "SELL"

TYPE_LIMIT = "LIMIT"
TYPE_MARKET = "MARKET"
TYPE_STOP = "STOP"
TYPE_STOP_MARKET = "STOP_MARKET"

TIF_GTC = "GTC"  # good till cancel
TIF_IOC = "IOC"  # immediate or cancel (taker only)
TIF_FOK = "FOK"  # fill or kill (all or nothing)
TIF_GTX = "GTX"  # post-only maker - reject if would cross

POSITION_BOTH = "BOTH"  # one-way mode (default)
POSITION_LONG = "LONG"
POSITION_SHORT = "SHORT"


class AsterV3Api:
    """One-method-per-endpoint wrapper around the V3 futures API."""

    def __init__(self, client: AsterV3Client) -> None:
        self._c = client

    # Connectivity & metadata - public

    async def ping(self) -> dict[str, Any]:
        """GET /fapi/v3/ping - health check, returns {}."""
        return cast("dict[str, Any]", await self._c.public_get("/v3/ping"))

    async def server_time(self) -> dict[str, int]:
        """GET /fapi/v3/time - server time in ms. Useful for drift checks."""
        return cast("dict[str, int]", await self._c.public_get("/v3/time"))

    async def exchange_info(self) -> dict[str, Any]:
        """GET /fapi/v3/exchangeInfo - trading rules, symbol precision, rate limits. This is the
        equivalent of CCXT's load_markets; call once at startup, cache the result, refresh daily.
        """
        return cast("dict[str, Any]", await self._c.public_get("/v3/exchangeInfo"))

    async def depth(self, symbol: str, limit: int = 100) -> dict[str, Any]:
        """GET /fapi/v3/depth - order book snapshot. Valid limits: 5, 10, 20, 50, 100 (weight 2), 500
        (weight 10), 1000 (weight 20).
        """
        return cast(
            "dict[str, Any]",
            await self._c.public_get("/v3/depth", {"symbol": symbol, "limit": limit}),
        )

    async def book_ticker(self, symbol: str | None = None) -> Any:
        """GET /fapi/v3/ticker/bookTicker - best bid/ask per symbol. Pass symbol to get one, omit to
        get all (heavy, weight 2).
        """
        return await self._c.public_get(
            "/v3/ticker/bookTicker",
            {"symbol": symbol} if symbol else None,
        )

    async def mark_price(self, symbol: str | None = None) -> Any:
        """GET /fapi/v3/premiumIndex - mark price, index price, funding rate, nextFundingTime.
        Essential for funding-arb strategy - this is where we read current funding predictions.
        """
        return await self._c.public_get(
            "/v3/premiumIndex",
            {"symbol": symbol} if symbol else None,
        )

    async def funding_rate_history(
        self,
        symbol: str | None = None,
        limit: int = 100,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[dict[str, Any]]:
        """GET /fapi/v3/fundingRate - historical funding rates."""
        params: dict[str, Any] = {"limit": limit}
        if symbol:
            params["symbol"] = symbol
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time
        return cast(
            "list[dict[str, Any]]",
            await self._c.public_get("/v3/fundingRate", params),
        )

    # Account state (private)

    async def account_balance(self) -> list[dict[str, Any]]:
        """GET /fapi/v3/balance - per-asset balances. Returns list of {asset, balance,
        crossWalletBalance, availableBalance, ...}.
        """
        return cast("list[dict[str, Any]]", await self._c.signed_get("/v3/balance"))

    async def account_info(self) -> dict[str, Any]:
        """GET /fapi/v3/account - comprehensive account state: total wallet balance, unrealized PnL,
        margin requirements, per-asset details, position details. Heavy endpoint, call sparingly.
        """
        return cast("dict[str, Any]", await self._c.signed_get("/v3/account"))

    async def position_risk(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """GET /fapi/v3/positionRisk - open positions with entry price, mark price, liquidation price,
        unrealized PnL, leverage. Primary source for our fetch_positions equivalent.
        """
        return cast(
            "list[dict[str, Any]]",
            await self._c.signed_get(
                "/v3/positionRisk",
                {"symbol": symbol} if symbol else None,
            ),
        )

    async def income_history(
        self,
        *,
        symbol: str | None = None,
        income_type: str | None = None,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """GET /fapi/v3/income - account income history (funding fees, realized PnL, commissions,
        transfers). Essential for funding-arb accounting: with income_type="FUNDING_FEE" we get the
        running tally of funding payments received/paid per symbol.
        """
        params: dict[str, Any] = {"limit": limit}
        if symbol:
            params["symbol"] = symbol
        if income_type:
            params["incomeType"] = income_type
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time
        return cast(
            "list[dict[str, Any]]",
            await self._c.signed_get("/v3/income", params),
        )

    async def user_trades(
        self,
        *,
        symbol: str,
        start_time: int | None = None,
        end_time: int | None = None,
        from_id: int | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """GET /fapi/v3/userTrades - account-level trade history for a symbol."""
        params: dict[str, Any] = {"symbol": symbol, "limit": limit}
        if start_time is not None:
            params["startTime"] = start_time
        if end_time is not None:
            params["endTime"] = end_time
        if from_id is not None:
            params["fromId"] = from_id
        return cast(
            "list[dict[str, Any]]",
            await self._c.signed_get("/v3/userTrades", params),
        )

    # Order placement (private)

    async def new_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        *,
        quantity: str | Decimal | None = None,
        price: str | Decimal | None = None,
        time_in_force: str | None = None,
        reduce_only: bool = False,
        position_side: str = POSITION_BOTH,
        client_order_id: str | None = None,
        stop_price: str | Decimal | None = None,
        close_position: bool = False,
        new_order_resp_type: str | None = None,  # <- NEW
    ) -> dict[str, Any]:
        """POST /fapi/v3/order - place a single order."""
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "positionSide": position_side,
        }
        if quantity is not None:
            params["quantity"] = str(quantity)
        if price is not None:
            params["price"] = str(price)
        if time_in_force is not None:
            params["timeInForce"] = time_in_force
        if reduce_only:
            params["reduceOnly"] = "true"
        if client_order_id is not None:
            params["newClientOrderId"] = client_order_id
        if stop_price is not None:
            params["stopPrice"] = str(stop_price)
        if close_position:
            params["closePosition"] = "true"
        if new_order_resp_type is not None:  # <- NEW
            params["newOrderRespType"] = new_order_resp_type
        return cast("dict[str, Any]", await self._c.signed_post("/v3/order", params))

    async def query_order(
        self,
        symbol: str,
        *,
        order_id: int | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """GET /fapi/v3/order - fetch order by exchange ID or client ID. One of order_id or
        client_order_id required.
        """
        if order_id is None and client_order_id is None:
            raise ValueError("query_order requires order_id or client_order_id")
        params: dict[str, Any] = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = order_id
        if client_order_id is not None:
            params["origClientOrderId"] = client_order_id
        return cast("dict[str, Any]", await self._c.signed_get("/v3/order", params))

    async def cancel_order(
        self,
        symbol: str,
        *,
        order_id: int | None = None,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        """DELETE /fapi/v3/order - cancel an active order. Returns the cancelled order's final state."""
        if order_id is None and client_order_id is None:
            raise ValueError("cancel_order requires order_id or client_order_id")
        params: dict[str, Any] = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = order_id
        if client_order_id is not None:
            params["origClientOrderId"] = client_order_id
        return cast("dict[str, Any]", await self._c.signed_delete("/v3/order", params))

    async def open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """GET /fapi/v3/openOrders - all open orders on symbol (or all if omitted - heavy, weight 40).
        Use per-symbol for routine scans.
        """
        return cast(
            "list[dict[str, Any]]",
            await self._c.signed_get(
                "/v3/openOrders",
                {"symbol": symbol} if symbol else None,
            ),
        )

    # Account configuration (private)
    # These are rarely called during normal operation but matter for bot
    # startup: set leverage and margin mode before first order.

    async def change_leverage(self, symbol: str, leverage: int) -> dict[str, Any]:
        """POST /fapi/v3/leverage - set initial leverage for symbol."""
        return cast(
            "dict[str, Any]",
            await self._c.signed_post(
                "/v3/leverage",
                {"symbol": symbol, "leverage": leverage},
            ),
        )

    async def change_margin_type(self, symbol: str, margin_type: str) -> dict[str, Any]:
        """POST /fapi/v3/marginType - 'ISOLATED' or 'CROSSED'. Our funding-arb strategy uses cross
        margin for capital efficiency; call this once per symbol at startup.
        """
        if margin_type not in ("ISOLATED", "CROSSED"):
            raise ValueError(f"margin_type must be ISOLATED or CROSSED, got {margin_type!r}")
        return cast(
            "dict[str, Any]",
            await self._c.signed_post(
                "/v3/marginType",
                {"symbol": symbol, "marginType": margin_type},
            ),
        )
