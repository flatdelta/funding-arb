"""HTX (Huobi) USDT-margined perpetual futures profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


@dataclass(frozen=True)
class HtxProfile(BaseExchangeBehaviour):
    name: str = "htx"
    supports_live_ccxt: bool = False
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # HTX USDT-perp standard non-VIP schedule (taker slightly below peers).
    default_taker_fee: Decimal = Decimal("0.0004")
    default_maker_fee: Decimal = Decimal("0.0002")
    ticker_has_bbo: bool = True
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("5")  # Deep CEX; matches binance/bybit calibration

    def default_exchange_type(self) -> str:  # pragma: no cover - live-only path; dry_run uses public quotes
        # HTX USDT-margined perpetuals live under CCXT's 'swap' type.
        return "swap"
