"""MEXC USDT-margined perpetual futures profile."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bot.infrastructure.exchanges.profile import (
    BaseExchangeBehaviour,
    balance_info,
    decimal_or_none,
    find_entry,
)


@dataclass(frozen=True)
class MexcProfile(BaseExchangeBehaviour):
    name: str = "mexc"
    supports_live_ccxt: bool = True
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # MEXC USDT-perp standard non-VIP schedule (taker 0.02% / maker 0.00%).
    default_taker_fee: Decimal = Decimal("0.0002")
    default_maker_fee: Decimal = Decimal("0")
    # MEXC's unified fetch_ticker carries best bid/ask (bid1/ask1).
    ticker_has_bbo: bool = True
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("5")  # Deep CEX; matches binance/bybit calibration

    def default_exchange_type(self) -> str:  # pragma: no cover - live-only path; dry_run uses public quotes
        # MEXC USDT-margined perpetuals live under the 'swap' type in CCXT.
        return "swap"

    # client order id
    def sanitize_client_order_id(self, raw: str) -> str:
        # Native ``externalOid`` caps at 32 chars; our UUID client ids are 36
        # with dashes. Stripping dashes yields exactly 32 hex chars -
        # deterministic and collision-free, and order matching uses the same
        # sanitized id on both the place and lookup sides.
        return raw.replace("-", "")

    def place_order_param_key(self) -> str:
        # Unified name; ccxt's contract create_order maps clientOrderId ->
        # externalOid. The Binance-style newClientOrderId is SPOT-only here.
        return "clientOrderId"

    def lookup_order_param_key(self) -> str:
        return "clientOrderId"

    # amount units
    def convert_amount_to_native(self, contract_size: Decimal, amount: Decimal) -> Decimal:
        # MEXC perps trade in CONTRACTS (`vol`), same as OKX - ccxt does not
        # auto-convert. DOGE has contractSize=100: sending token quantities
        # unconverted would place a 100x oversized order.
        if contract_size == 1 or contract_size <= 0:
            return amount
        return amount / contract_size

    def convert_filled_to_tokens(self, contract_size: Decimal, native_qty: Decimal) -> Decimal:
        # Inverse - contracts back to tokens for persistence/PnL math.
        if contract_size == 1 or contract_size <= 0:
            return native_qty
        return native_qty * contract_size

    # leverage / margin
    def margin_mode_call_supported(self) -> bool:
        # Margin mode rides per order (openType, cross by default) and per
        # leverage call; ccxt's set_margin_mode maps to switch-leverage which
        # rejects a plain pre-open call (needs positionId/direction).
        return False

    def leverage_calls(self, leverage: int) -> list[dict[str, Any]]:
        # Positionless set_leverage requires openType + positionType and tracks
        # the two sides independently - set both, cross margin.
        return [
            {"openType": 2, "positionType": 1},
            {"openType": 2, "positionType": 2},
        ]

    # account equity
    # contract account/assets: ccxt's `total` is availableBalance +
    # frozenBalance, which misses both the position margin and the unrealised
    # PnL - with a position open it under-reports by the whole leg. The row's
    # `equity` is the account value.
    def account_equity(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        info = balance_info(raw_balance)
        row = find_entry(info.get("data"), "currency", settlement_currency) if isinstance(info, Mapping) else None
        return decimal_or_none(row.get("equity")) if row is not None else None
