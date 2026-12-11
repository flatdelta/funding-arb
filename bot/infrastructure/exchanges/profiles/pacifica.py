"""Pacifica (Solana order-book perp DEX) profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


@dataclass(frozen=True)
class PacificaProfile(BaseExchangeBehaviour):
    name: str = "pacifica"
    # Dry-run scan only - no live-trading client is constructed for pacifica.
    supports_live_ccxt: bool = False
    requires_passphrase: bool = False
    requires_user_address: bool = False
    default_taker_fee: Decimal = Decimal("0.0004")
    default_maker_fee: Decimal = Decimal("0.00015")
    # pacifica `fetch_ticker` carries no bid/ask -> quote via order book.
    ticker_has_bbo: bool = False
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("25")  # thin DEX; mirrors Lighter calibration

    def to_ccxt_symbol(self, bot_symbol: str) -> str:
        # Pacifica perps settle in USDC: 'BTCUSDT' -> 'BTC/USDC:USDC'. The
        # data_daemon normalises Pacifica's native USDC symbols to the canonical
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
