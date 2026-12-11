"""Bitget USDT-margined perpetual futures profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


@dataclass(frozen=True)
class BitgetProfile(BaseExchangeBehaviour):
    name: str = "bitget"
    supports_live_ccxt: bool = True
    requires_passphrase: bool = True  # Bitget requires passphrase like OKX
    requires_user_address: bool = False
    # Bitget USDT-perp standard taker fee for non-VIP.
    default_taker_fee: Decimal = Decimal("0.0006")
    default_maker_fee: Decimal = Decimal("0.0002")
    ticker_has_bbo: bool = True
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("6")  # Deep CEX, slightly wider than binance/okx

    def default_exchange_type(self) -> str:  # pragma: no cover - live-only path; dry_run uses public quotes
        # USDT-margined perpetuals on bitget live under the 'swap' type in
        # CCXT's unified taxonomy.
        return "swap"

    def inject_position_side(
        self,
        *,
        side: str,
        reduce_only: bool,
        params: dict[str, Any],
    ) -> dict[str, Any]:  # pragma: no cover - live-only path
        return {**params, "oneWayMode": True}

    def place_order_param_key(self) -> str:
        # Bitget uses `clientOid` for the client order id (native API name).
        # The Binance default doesn't apply.
        return "clientOid"

    def lookup_order_param_key(self) -> str:
        return "clientOid"
