"""edgeX (StarkEx order-book perp DEX) profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


if TYPE_CHECKING:
    from bot.application.ports.exchange_gateway import ExchangeGateway
    from bot.infrastructure.exchanges.profile import GatewayBuildContext


@dataclass(frozen=True)
class EdgexProfile(BaseExchangeBehaviour):
    name: str = "edgex"
    supports_live_ccxt: bool = False
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # edgeX defaultTakerFeeRate / defaultMakerFeeRate (per-contract in metadata);
    # dry_run uses `dex_taker_fees` from config for the scan, so these are only a
    # fee-provider fallback.
    default_taker_fee: Decimal = Decimal("0.00038")
    default_maker_fee: Decimal = Decimal("0.0001")
    # edgeX exposes no ticker BBO -> quote via order book.
    ticker_has_bbo: bool = False
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("25")  # thin DEX; mirrors Lighter calibration

    def make_metadata_client(self) -> object:
        from bot.infrastructure.exchanges.edgex import EdgexPublicClient

        return EdgexPublicClient()

    def to_ccxt_symbol(self, bot_symbol: str) -> str:
        # edgeX is USDC-collateralised: 'BTCUSDT' -> 'BTC/USDC:USDC'. The
        # data_daemon normalises edgeX's 'BTCUSD' markets to the canonical
        # '...USDT' form; this reverses that for the quote/tradability path.
        if bot_symbol.endswith("USDT"):
            return f"{bot_symbol[:-4]}/USDC:USDC"
        return bot_symbol  # pragma: no cover - non-USDT-perp passthrough

    def from_ccxt_symbol(self, ccxt_symbol: str) -> str:
        # Inverse of to_ccxt_symbol: 'BTC/USDC:USDC' -> 'BTCUSDT'.
        pair = ccxt_symbol.split(":", 1)[0] if ":" in ccxt_symbol else ccxt_symbol
        base = pair.split("/")[0] if "/" in pair else pair
        return f"{base}USDT"

    def build_real_gateway(self, ctx: GatewayBuildContext) -> ExchangeGateway:
        """edgeX TESTNET/LIVE goes through the native ``EdgexGateway`` (official edgex-python-sdk: HMAC
        auth + EIP-712 order signing).
        """
        import os

        from bot.application.trading_mode import TradingMode
        from bot.infrastructure.exchanges.edgex.builders import build_edgex_gateway

        suffix = ctx.mode.credential_suffix
        return build_edgex_gateway(
            account_id=int(os.environ[f"EDGEX{suffix}_ACCOUNT_ID"]),
            api_key=os.environ[f"EDGEX{suffix}_API_KEY"],
            api_passphrase=os.environ[f"EDGEX{suffix}_API_PASSPHRASE"],
            api_secret=os.environ[f"EDGEX{suffix}_API_SECRET"],  # pragma: allowlist secret
            trading_private_key=os.environ[f"EDGEX{suffix}_TRADING_PRIVATE_KEY"],  # pragma: allowlist secret
            is_mainnet=ctx.mode is TradingMode.LIVE,
        )
