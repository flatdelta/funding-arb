"""Aster v3 (DEX) perpetual futures profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


if TYPE_CHECKING:
    from bot.application.ports.exchange_gateway import ExchangeGateway
    from bot.infrastructure.exchanges.profile import (
        FilterBootstrapContext,
        GatewayBuildContext,
    )


_ASTER_RATE_8H_DIVISOR = Decimal(8)


# Aster testnet fapi host, discovered from official docs. Only used for the
# public-quotes CCXT client that doesn't sign requests; live trading routes
# through AsterV3Gateway with EIP-712 signing.
_ASTER_TESTNET_FAPI = "https://fapi.asterdex-testnet.com/fapi"


@dataclass(frozen=True)
class AsterProfile(BaseExchangeBehaviour):
    name: str = "aster"
    supports_live_ccxt: bool = True
    requires_passphrase: bool = False
    # Aster's V3 signer pattern: user wallet address + agent wallet address +
    # agent private key. Replaces the API key+secret used by CEXes.
    requires_user_address: bool = True
    default_taker_fee: Decimal = Decimal("0.00045")
    default_maker_fee: Decimal = Decimal("0.0001")
    # Aster's `fetch_ticker` does not return bid/ask - it only carries
    # last/close. Quote callers must go straight to the orderbook.
    ticker_has_bbo: bool = False
    # Aster's depth=1 is occasionally malformed; depth=5 is reliable.
    min_orderbook_depth: int = 5
    half_spread_bps: Decimal = Decimal("20")

    # Behaviour overrides

    def configure_for_testnet(self, client: Any) -> None:
        # Aster's CCXT class has no usable testnet - urls["test"] is None, so
        # set_sandbox_mode() raises (NotSupported in older ccxt, TypeError in
        # 4.5.56+ where it dereferences the None test URL). We override the fapi
        # host to the testnet endpoint directly instead.
        client.urls["api"]["fapiPublic"] = _ASTER_TESTNET_FAPI
        client.urls["api"]["fapiPrivate"] = _ASTER_TESTNET_FAPI

    def normalize_funding_rate_to_hourly(
        self,
        *,
        rate: Decimal,
        rate_8h: Decimal,
        csv_iv: Decimal,
    ) -> Decimal:
        # Aster's `rate` field carries the per-period rate (the cadence varies
        # per symbol: 1h / 2h / 4h / 8h), and `rate_8h` is the
        # daemon-normalised 8h-equivalent. Prefer `rate_8h` because it
        # collapses the per-symbol cadence variation into one canonical basis,
        # then divide by 8 to get hourly.
        del csv_iv  # captured by the protocol shape, unused here
        if rate_8h != 0:
            return rate_8h / _ASTER_RATE_8H_DIVISOR
        return rate

    def default_maker_offset_bps(self) -> Decimal:
        return Decimal("1")

    def build_real_gateway(self, ctx: GatewayBuildContext) -> ExchangeGateway:
        """Aster TESTNET/LIVE goes through the V3 EIP-712 native gateway."""
        from bot.infrastructure.exchanges.aster_v3.gateway import AsterV3Gateway

        if ctx.aster_api is None:
            raise RuntimeError(
                "AsterProfile.build_real_gateway called without aster_api; "
                "AsterV3ApiHolder.api is None despite aster being in trading_dex.",
            )
        return AsterV3Gateway(ctx.aster_api, symbol_filters=ctx.symbol_filters)

    async def bootstrap_symbol_filters(
        self,
        ctx: FilterBootstrapContext,
    ) -> object | None:
        """Aster has its own filter loader fed by `AsterV3Api.exchange_info()`."""
        if ctx.aster_api is None:
            # Aster not in trading_dex - bootstrap is a no-op for this venue.
            # The bootstrap site logs and downstream code rejects entries via
            # EXCHANGE_UNAVAILABLE if anyone tries to trade.
            return None
        await ctx.aster_loader.load(ctx.aster_api)  # type: ignore[attr-defined]
        return None
