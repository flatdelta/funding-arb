"""KuCoin Futures USDT-margined perpetual profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


@dataclass(frozen=True)
class KucoinProfile(BaseExchangeBehaviour):
    name: str = "kucoin"
    supports_live_ccxt: bool = True
    requires_passphrase: bool = True
    requires_user_address: bool = False
    # KuCoin Futures standard non-VIP schedule.
    default_taker_fee: Decimal = Decimal("0.0006")
    default_maker_fee: Decimal = Decimal("0.0002")
    ticker_has_bbo: bool = True
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("5")  # Deep CEX; matches binance/bybit calibration

    def default_exchange_type(self) -> str:  # pragma: no cover - live-only path; dry_run uses public quotes
        return "swap"

    # client order id
    def place_order_param_key(self) -> str:
        # Native param; ccxt reads clientOid|clientOrderId on create and
        # forwards as clientOid. Dashed UUIDs round-trip (verified live).
        return "clientOid"

    def lookup_order_param_key(self) -> str:
        return "clientOid"

    # order params
    def inject_position_side(
        self,
        *,
        side: str,
        reduce_only: bool,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        # KuCoin rejects orders whose margin mode doesn't match the symbol's
        # configured mode (330005). We run cross everywhere; inject it on every
        # order - same hook bitget uses for its one-way-mode flag.
        return {**params, "marginMode": "cross"}

    # amount units
    def convert_amount_to_native(self, contract_size: Decimal, amount: Decimal) -> Decimal:
        # KuCoin Futures trades in CONTRACTS (DOGE contractSize=100), same as
        # OKX/mexc - ccxt does not auto-convert.
        if contract_size == 1 or contract_size <= 0:
            return amount
        return amount / contract_size

    def convert_filled_to_tokens(self, contract_size: Decimal, native_qty: Decimal) -> Decimal:
        # Inverse - contracts back to tokens for persistence/PnL math.
        if contract_size == 1 or contract_size <= 0:
            return native_qty
        return native_qty * contract_size
