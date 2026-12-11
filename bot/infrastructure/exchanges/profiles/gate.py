"""Gate.io USDT-margined perpetual futures profile."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bot.infrastructure.exchanges.profile import (
    BaseExchangeBehaviour,
    balance_info,
    decimal_or_none,
    first_mapping,
)


@dataclass(frozen=True)
class GateProfile(BaseExchangeBehaviour):
    name: str = "gate"
    supports_live_ccxt: bool = True
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # Gate USDT-perp standard non-VIP schedule.
    default_taker_fee: Decimal = Decimal("0.0005")
    default_maker_fee: Decimal = Decimal("0.0002")
    ticker_has_bbo: bool = True
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("5")  # Deep CEX; matches binance/bybit calibration

    def default_exchange_type(self) -> str:  # pragma: no cover - live-only path; dry_run uses public quotes
        # Gate USDT-margined perpetuals live under CCXT's 'swap' type.
        return "swap"

    # client order id
    def sanitize_client_order_id(self, raw: str) -> str:
        # Native ``text`` must start with "t-" and caps at 28 chars total. "t-"
        # + 26 hex chars of the UUID = deterministic and 104 bits of
        # uniqueness; the same sanitized id is used on place and lookup.
        return "t-" + raw.replace("-", "")[:26]

    def place_order_param_key(self) -> str:
        # ccxt gate reads text|clientOrderId and sends native ``text``.
        return "clientOrderId"

    def lookup_order_param_key(self) -> str:
        return "clientOrderId"

    # leverage / margin
    def margin_mode_call_supported(self) -> bool:
        # ccxt gate has no set_margin_mode; cross rides through the
        # set_leverage params instead (leverage_calls below).
        return False

    def leverage_calls(self, leverage: int) -> list[dict[str, Any]]:
        # marginMode=cross makes ccxt encode gate's cross semantics (leverage=0
        # + cross_leverage_limit=<requested>).
        return [{"marginMode": "cross"}]

    # amount units
    def convert_amount_to_native(self, contract_size: Decimal, amount: Decimal) -> Decimal:
        # Gate perps trade in CONTRACTS (DOGE contractSize=10) - ccxt does not
        # auto-convert; without division orders are 10x oversized.
        if contract_size == 1 or contract_size <= 0:
            return amount
        return amount / contract_size

    def convert_filled_to_tokens(self, contract_size: Decimal, native_qty: Decimal) -> Decimal:
        # Inverse - contracts back to tokens for persistence/PnL math.
        if contract_size == 1 or contract_size <= 0:
            return native_qty
        return native_qty * contract_size

    # account equity / maintenance
    # gate's futures account reports `total` (wallet) and `unrealised_pnl` side
    # by side; ccxt keeps only `total`.
    def account_equity(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        del settlement_currency  # single-currency (USDT settle) account
        account = first_mapping(balance_info(raw_balance))
        if account is None:
            return None
        total = decimal_or_none(account.get("total"))
        upnl = decimal_or_none(account.get("unrealised_pnl"))
        if total is None:
            return None
        return total + (upnl or Decimal(0))

    def maintenance_margin(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        del settlement_currency
        account = first_mapping(balance_info(raw_balance))
        return decimal_or_none(account.get("maintenance_margin")) if account is not None else None
