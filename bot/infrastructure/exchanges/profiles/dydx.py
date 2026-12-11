"""dYdX v4 (Cosmos appchain order-book perp DEX) profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


@dataclass(frozen=True)
class DydxProfile(BaseExchangeBehaviour):
    name: str = "dydx"
    # Dry-run scan only - no live-trading client is constructed for dydx.
    supports_live_ccxt: bool = False
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # dYdX v4 base-tier fees (ccxt market metadata reports None): taker 0.05%,
    # maker 0.01%. dry_run uses `dex_taker_fees` from config for the scan.
    default_taker_fee: Decimal = Decimal("0.0005")
    default_maker_fee: Decimal = Decimal("0.0001")
    # ccxt.dydx exposes no ticker -> quote via order book.
    ticker_has_bbo: bool = False
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("25")  # thin DEX; mirrors Lighter calibration

    def to_ccxt_symbol(self, bot_symbol: str) -> str:
        # dYdX v4 perps settle in USDC: 'BTCUSDT' -> 'BTC/USDC:USDC'. The
        # data_daemon normalises dYdX's 'BTC-USD' markets to the canonical
        # '...USDT' form; this reverses that for the public-quote path.
        if bot_symbol.endswith("USDT"):
            return f"{bot_symbol[:-4]}/USDC:USDC"
        return bot_symbol  # pragma: no cover - non-USDT-perp passthrough

    def from_ccxt_symbol(self, ccxt_symbol: str) -> str:
        # Inverse of to_ccxt_symbol: 'BTC/USDC:USDC' -> 'BTCUSDT'. The bot's
        # canonical symbol is always '{base}USDT' regardless of settle currency.
        pair = ccxt_symbol.split(":", 1)[0] if ":" in ccxt_symbol else ccxt_symbol
        base = pair.split("/")[0] if "/" in pair else pair
        return f"{base}USDT"
