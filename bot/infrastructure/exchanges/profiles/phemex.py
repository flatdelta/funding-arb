"""Phemex USDT-margined perpetual profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour, PositionFillResolution


@dataclass(frozen=True)
class PhemexProfile(BaseExchangeBehaviour):
    name: str = "phemex"
    supports_live_ccxt: bool = True
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # Phemex USDT-perp standard non-VIP schedule.
    default_taker_fee: Decimal = Decimal("0.0006")
    default_maker_fee: Decimal = Decimal("0.0001")
    # Phemex's unified fetch_ticker carries no bid/ask (and a mis-scaled last),
    # so quote callers must read the order book directly.
    ticker_has_bbo: bool = False
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("5")  # Deep CEX; matches binance/bybit calibration

    def default_exchange_type(self) -> str:  # pragma: no cover - live-only path; dry_run uses public quotes
        return "swap"

    # client order id
    def place_order_param_key(self) -> str:
        # ccxt phemex create_order reads clOrdID|clientOrderId from params and
        # sends native clOrdID; the Binance-shape newClientOrderId default
        # would be silently dropped.
        return "clientOrderId"

    def lookup_order_param_key(self) -> str:
        # cancel_order / fetch_order read clientOrderId|clOrdID.
        return "clientOrderId"

    # order params
    def apply_time_in_force(self, params: dict[str, Any], time_in_force: str) -> dict[str, Any]:
        # ccxt phemex forwards `timeInForce` verbatim into the signed request,
        # and the venue's enum is spelled out: GoodTillCancel /
        # ImmediateOrCancel / FillOrKill / PostOnly. The unified "IOC" would be
        # a 400.
        spelled = {"IOC": "ImmediateOrCancel", "FOK": "FillOrKill", "GTC": "GoodTillCancel"}
        out = dict(params)
        out["timeInForce"] = spelled.get(time_in_force, time_in_force)
        return out

    # leverage / margin
    def margin_mode_extra_params(self, leverage: int) -> dict[str, Any]:
        # ccxt's set_margin_mode for USDT markets raises ArgumentsRequired
        # without a leverage param (it drives the same g-positions/leverage
        # endpoint: cross is encoded as a negative leverageRr internally).
        return {"leverage": leverage}

    # fill resolution
    def position_fill_resolution(self) -> PositionFillResolution:
        return PositionFillResolution(
            confirm_budget_sec=15.0,
            price_budget_sec=90.0,
            poll_interval_sec=1.0,
        )
