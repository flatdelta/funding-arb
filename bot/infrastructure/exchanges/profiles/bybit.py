"""Bybit USDT-margined perpetual futures profile."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bot.infrastructure.exchanges.profile import (
    BaseExchangeBehaviour,
    balance_info,
    decimal_or_none,
    find_entry,
    first_mapping,
)


@dataclass(frozen=True)
class BybitProfile(BaseExchangeBehaviour):
    name: str = "bybit"
    supports_live_ccxt: bool = True
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # Bybit USDT-perp standard taker fee for non-VIP. Same value the bt
    # simulator's _DEFAULT_TAKER_FEES already used historically.
    default_taker_fee: Decimal = Decimal("0.00055")
    default_maker_fee: Decimal = Decimal("0.0002")
    ticker_has_bbo: bool = True
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("5")  # Deep CEX; matches binance calibration

    def default_exchange_type(self) -> str:  # pragma: no cover - live-only path; dry_run uses public quotes
        # USDT-margined perpetuals on bybit live under the 'swap' type in
        # CCXT's unified taxonomy (same as okx). 'future' would route to
        # inverse/dated futures which we don't trade.
        return "swap"

    def extra_fetch_order_params(self) -> dict[str, Any]:  # pragma: no cover - live-only path
        # CCXT bybit's fetchOrder warns when the order may not be in the last
        # 500 orders. Acknowledging silences the warning and avoids
        # ArgumentsRequired being raised during poll.
        return {"acknowledged": True}

    def place_order_param_key(self) -> str:
        # Bybit stores our client id under `orderLinkId` (its native API
        # field). The Binance-compatible default `newClientOrderId` is silently
        # ignored, which then breaks fetch/cancel by client id.
        return "orderLinkId"

    def lookup_order_param_key(self) -> str:
        return "orderLinkId"

    def funding_received_from_amount(self, amount: Decimal) -> Decimal:
        # Negate: ccxt's bybit `parse_income` returns amount=execFee, and bybit
        # encodes funding as a *fee* (positive execFee = paid, negative =
        # credited). Our ledger convention is received-positive, so received =
        # -summed_amount.
        return -amount

    # account equity / maintenance
    # ccxt's `total` on a UNIFIED account is the coin's `walletBalance`, which
    # excludes unrealised PnL; the coin row also carries `equity` (=
    # walletBalance + unrealisedPnl) and `totalPositionMM`.
    def _unified_coin(self, raw_balance: Mapping[str, Any], settlement_currency: str) -> Mapping[str, Any] | None:
        info = balance_info(raw_balance)
        result = info.get("result") if isinstance(info, Mapping) else None
        account = first_mapping(result.get("list")) if isinstance(result, Mapping) else None
        return find_entry(account.get("coin"), "coin", settlement_currency) if account is not None else None

    def account_equity(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        coin = self._unified_coin(raw_balance, settlement_currency)
        return decimal_or_none(coin.get("equity")) if coin is not None else None

    def maintenance_margin(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        coin = self._unified_coin(raw_balance, settlement_currency)
        return decimal_or_none(coin.get("totalPositionMM")) if coin is not None else None
