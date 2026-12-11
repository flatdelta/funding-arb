"""Apex (Apex Omni) DEX perpetual futures profile."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bot.infrastructure.exchanges.profile import BaseExchangeBehaviour


@dataclass(frozen=True)
class ApexProfile(BaseExchangeBehaviour):
    name: str = "apex"
    # Dry-run scan only - no live-trading client is constructed for apex.
    supports_live_ccxt: bool = False
    requires_passphrase: bool = False
    requires_user_address: bool = False
    default_taker_fee: Decimal = Decimal("0.0002")
    default_maker_fee: Decimal = Decimal("0.0005")
    # apex `fetch_ticker` carries no bid/ask -> quote via order book.
    ticker_has_bbo: bool = False
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("25")  # thin DEX; mirrors Lighter calibration

    # order params
    def apply_time_in_force(self, params: dict[str, Any], time_in_force: str) -> dict[str, Any]:
        # apex's own enum is spelled out (GOOD_TIL_CANCEL / POST_ONLY /
        # IMMEDIATE_OR_CANCEL), and ccxt 4.5.56 does not translate the unified
        # name into it: `apex.py` uppercases the param (`safe_string_upper` ->
        # "IOC") and then tests it against the LOWERCASE literal `'ioc'`, so
        # the branch can never fire and "IOC" is forwarded verbatim to a venue
        # that does not know the word. Send apex's spelling directly - it
        # passes ccxt's not-None check and skips the dead branch untouched.
        spelled = {"IOC": "IMMEDIATE_OR_CANCEL", "FOK": "FILL_OR_KILL", "GTC": "GOOD_TIL_CANCEL"}
        out = dict(params)
        out["timeInForce"] = spelled.get(time_in_force, time_in_force)
        return out
