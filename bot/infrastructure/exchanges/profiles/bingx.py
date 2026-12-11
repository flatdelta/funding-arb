"""BingX USDT-margined perpetual futures profile."""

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
)


@dataclass(frozen=True)
class BingxProfile(BaseExchangeBehaviour):
    name: str = "bingx"
    supports_live_ccxt: bool = True
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # BingX USDT-perp standard non-VIP schedule.
    default_taker_fee: Decimal = Decimal("0.0005")
    default_maker_fee: Decimal = Decimal("0.0002")
    ticker_has_bbo: bool = True
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("5")  # Deep CEX; matches binance/bybit calibration

    def default_exchange_type(self) -> str:  # pragma: no cover - live-only path; dry_run uses public quotes
        # BingX USDT-margined perpetuals live under CCXT's 'swap' type.
        return "swap"

    # client order id
    def place_order_param_key(self) -> str:
        # ccxt bingx maps unified clientOrderId -> native clientOrderID on swap
        # create_order; 36-char dashed UUIDs pass verbatim.
        return "clientOrderId"

    def lookup_order_param_key(self) -> str:
        # fetch_order does not map the unified name - the raw query param
        # (capital ID) goes straight into the signed request.
        return "clientOrderID"

    def lookup_order_id_placeholder(self) -> str | None:
        # Client-id-only lookups must pass id="" - ccxt serialises id=None as a
        # literal ``orderId=None`` and bingx 109400-rejects the request
        # (verified live during onboarding).
        return ""

    # order placement
    def inject_position_side(
        self,
        *,
        side: str,
        reduce_only: bool,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        # One-way mode: every order (open and reduceOnly close) carries
        # positionSide=both. Hedge-mode accounts would need LONG/SHORT - our
        # accounts are flipped to one-way at onboarding.
        return {**params, "positionSide": "BOTH"}

    # leverage / margin
    def leverage_calls(self, leverage: int) -> list[dict[str, Any]]:
        # One-way mode: a single call with side=both sets both buckets. (Hedge
        # mode 109400-rejects both and demands LONG/SHORT/all.)
        return [{"side": "BOTH"}]

    # account equity
    # swap v3 balance: ccxt's `total` is availableMargin + usedMargin (=
    # `balance`, wallet only); the row carries `equity` with unrealised PnL.
    def account_equity(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        info = balance_info(raw_balance)
        row = find_entry(info.get("data"), "asset", settlement_currency) if isinstance(info, Mapping) else None
        return decimal_or_none(row.get("equity")) if row is not None else None
