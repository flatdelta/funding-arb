"""Backpack USDC-margined perpetual profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


@dataclass(frozen=True)
class BackpackProfile(BaseExchangeBehaviour):
    name: str = "backpack"
    supports_live_ccxt: bool = False
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # Backpack perp standard non-VIP schedule.
    default_taker_fee: Decimal = Decimal("0.0005")
    default_maker_fee: Decimal = Decimal("0.0002")
    # Backpack's ticker has no bid/ask; quote callers go to the order book.
    ticker_has_bbo: bool = False
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("5")

    def default_exchange_type(self) -> str:  # pragma: no cover - live-only path; dry_run uses public quotes
        return "swap"

    def to_ccxt_symbol(self, bot_symbol: str) -> str:
        # Backpack perps settle in USDC: 'BTCUSDT' -> 'BTC/USDC:USDC'. The data
        # daemon normalises Backpack's native USDC ids to the canonical
        # '...USDT' form; this reverses it for the CCXT public-quote path.
        if bot_symbol.endswith("USDT"):
            return f"{bot_symbol[:-4]}/USDC:USDC"
        return bot_symbol  # pragma: no cover - non-USDT-perp passthrough

    def from_ccxt_symbol(self, ccxt_symbol: str) -> str:
        # Inverse: 'SOL/USDC:USDC' -> 'SOLUSDT'. Canonical bot symbol is always
        # '{base}USDT' regardless of the venue's settle currency.
        pair = ccxt_symbol.split(":", 1)[0] if ":" in ccxt_symbol else ccxt_symbol
        base = pair.split("/")[0] if "/" in pair else pair
        return f"{base}USDT"
