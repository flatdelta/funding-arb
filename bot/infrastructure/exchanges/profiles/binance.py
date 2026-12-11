"""Binance USD-M perpetual futures profile."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bot.infrastructure.exchanges.profile import (
    LEVERAGE_ERROR_TRADFI_PERPS_AGREEMENT_REQUIRED,
    BaseExchangeBehaviour,
    balance_info,
    decimal_or_none,
)


@dataclass(frozen=True)
class BinanceProfile(BaseExchangeBehaviour):
    name: str = "binance"
    supports_live_ccxt: bool = True
    requires_passphrase: bool = False
    requires_user_address: bool = False
    default_taker_fee: Decimal = Decimal("0.0004")
    default_maker_fee: Decimal = Decimal("0.0002")
    ticker_has_bbo: bool = True
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("5")

    # Behaviour overrides

    def configure_for_testnet(self, client: Any) -> None:
        # Binance deprecated the standalone futures testnet in mid-2025 and
        # migrated to unified Demo Trading (same site handles spot + futures).
        # CCXT 4.5.6+ exposes this via `enable_demo_trading`, which routes
        # fapi* to demo-fapi.binance.com instead of the retired
        # testnet.binancefuture.com.
        client.enable_demo_trading(True)

    def classify_leverage_error(self, exc: Exception) -> str | None:
        # Binance TradFi-Perps require a signed user agreement before orders
        # are accepted. The error surfaces as -4411 with "Please sign
        # TradFi-Perps agreement contract fapi".
        msg = str(exc).lower()
        if (
            "-4411" in msg or "tradfi-perps agreement" in msg
        ):  # pragma: no cover - tradfi-perps guard, no replay test fixture
            return LEVERAGE_ERROR_TRADFI_PERPS_AGREEMENT_REQUIRED
        return None

    # maintenance margin
    # fapi /v3/account: ccxt's `total` is already `marginBalance` (wallet +
    # unrealised PnL); `totalMaintMargin` is the account's liquidation line in
    # binance's own tiers.
    def maintenance_margin(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        del settlement_currency  # account-level figure, USDT-margined
        info = balance_info(raw_balance)
        return decimal_or_none(info.get("totalMaintMargin")) if isinstance(info, Mapping) else None
