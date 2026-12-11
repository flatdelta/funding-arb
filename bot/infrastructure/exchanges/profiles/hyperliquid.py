"""Hyperliquid (DEX) perpetual futures profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


if TYPE_CHECKING:
    from bot.application.ports.exchange_gateway import ExchangeGateway
    from bot.infrastructure.exchanges.profile import GatewayBuildContext


@dataclass(frozen=True)
class HyperliquidProfile(BaseExchangeBehaviour):
    name: str = "hyperliquid"
    # CCXT live trading stays disabled: `build_ccxt_client` raises for HL. Live
    # trading goes through the native HyperliquidGateway via the
    # `build_real_gateway` override below, not the CCXT factory.
    supports_live_ccxt: bool = False
    requires_passphrase: bool = False
    requires_user_address: bool = True
    default_taker_fee: Decimal = Decimal("0.000432")
    default_maker_fee: Decimal = Decimal("0.000144")
    # ccxt.hyperliquid `fetch_ticker` is emulated from the order book; go
    # straight to the book for quotes (mirrors Lighter).
    ticker_has_bbo: bool = False
    min_orderbook_depth: int = 1
    # Hyperliquid live trading is out-of-scope for now. Placeholder by analogy
    # with Aster (similar DEX class).
    half_spread_bps: Decimal = Decimal("20")

    def to_ccxt_symbol(self, bot_symbol: str) -> str:
        # Hyperliquid perps settle in USDC: 'BTCUSDT' -> 'BTC/USDC:USDC'. The
        # data_daemon normalises HL's native symbols to the canonical '...USDT'
        # form on write; this reverses that for the CCXT public-quote path.
        if bot_symbol.endswith("USDT"):
            return f"{bot_symbol[:-4]}/USDC:USDC"
        return bot_symbol  # pragma: no cover - non-USDT-perp passthrough

    def from_ccxt_symbol(self, ccxt_symbol: str) -> str:
        # Inverse of to_ccxt_symbol: 'BTC/USDC:USDC' -> 'BTCUSDT'. The bot's
        # canonical symbol is always '{base}USDT' regardless of the venue's
        # settle currency, matching the data_daemon's normalisation.
        pair = ccxt_symbol.split(":", 1)[0] if ":" in ccxt_symbol else ccxt_symbol
        base = pair.split("/")[0] if "/" in pair else pair
        return f"{base}USDT"

    def post_only_supported(self) -> bool:
        # HL supports post-only via TIF=Alo (Add-Liquidity-Only). The native
        # gateway reads ``request.post_only`` directly in its translation
        # layer; it does not use the CCXT-shape ``apply_post_only`` from the
        # base class.
        return True

    def build_real_gateway(self, ctx: GatewayBuildContext) -> ExchangeGateway:
        """HL TESTNET/LIVE goes through the native ``HyperliquidGateway``."""
        import os

        from bot.application.trading_mode import TradingMode
        from bot.infrastructure.exchanges.hyperliquid.builders import (
            build_hyperliquid_gateway,
        )

        is_mainnet = ctx.mode is TradingMode.LIVE
        suffix = ctx.mode.credential_suffix
        # Unified-mode flag: env var "1"/"true" -> True; default False
        # (segregated spot/perp wallets, requires explicit transfers).
        unified_env = os.environ.get(f"HYPERLIQUID{suffix}_UNIFIED_MARGIN", "")
        unified_margin = unified_env.lower() in ("1", "true", "yes")
        return build_hyperliquid_gateway(
            master_address=os.environ[f"HYPERLIQUID{suffix}_USER_ADDRESS"],
            agent_private_key=os.environ[f"HYPERLIQUID{suffix}_AGENT_PRIVATE_KEY"],  # pragma: allowlist secret
            is_mainnet=is_mainnet,
            unified_margin=unified_margin,
        )
