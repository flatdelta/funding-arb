"""OKX swap (perpetual futures) profile."""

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


# OKX clOrdId: alphanumerics only, max 32 chars.
_OKX_MAX_CLORD_ID = 32


@dataclass(frozen=True)
class OkxProfile(BaseExchangeBehaviour):
    name: str = "okx"
    supports_live_ccxt: bool = True
    # OKX requires an API passphrase in addition to key+secret.
    requires_passphrase: bool = True
    requires_user_address: bool = False
    default_taker_fee: Decimal = Decimal("0.0005")
    default_maker_fee: Decimal = Decimal("0.0002")
    ticker_has_bbo: bool = True
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("8")

    # Behaviour overrides

    def default_exchange_type(self) -> str:
        # OKX swap (perpetual) market type.
        return "swap"

    def configure_for_testnet(
        self, client: Any
    ) -> None:  # pragma: no cover - testnet wiring; live runtime exercises it
        client.set_sandbox_mode(True)
        client.options["fetchCurrencies"] = False

    def sanitize_client_order_id(self, raw: str) -> str:
        # OKX clOrdId: alphanumerics only, max 32 chars. A dash-separated
        # 36-char UUID4 round-trips to its 32-char hex form (4 structural
        # dashes stripped, all 128 random bits preserved).
        cleaned = "".join(c for c in raw if c.isalnum())
        return cleaned[:_OKX_MAX_CLORD_ID]

    def place_order_param_key(self) -> str:
        # OKX's create_order param carrying our client id.
        return "clOrdId"

    def lookup_order_param_key(self) -> str:
        # OKX's fetch_order/cancel_order param - same field as on placement.
        return "clOrdId"

    def inject_position_side(
        self,
        *,
        side: str,
        reduce_only: bool,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        # OKX hedge mode requires `posSide` on every order ('long' for
        # long-leg, 'short' for short-leg). One-way mode rejects the param with
        # 51000 "posSide error"; hedge mode rejects orders without it with the
        # same message.
        is_long_side = side.lower() == "long"
        # Hedge-mode rule: posSide identifies the bucket. Open long =
        # posSide=long; close long = posSide=long (still flattening the 'long'
        # bucket even though side=sell).
        opening_pos_side = "long" if is_long_side else "short"
        closing_pos_side = "short" if is_long_side else "long"
        pos_side = closing_pos_side if reduce_only else opening_pos_side
        return {**params, "posSide": pos_side}

    def convert_amount_to_native(self, contract_size: Decimal, amount: Decimal) -> Decimal:
        # OKX perps trade in CONTRACTS, not base tokens. Each symbol has a
        # `contractSize` (e.g. 10 for ENJ/USDT:USDT means 1 contract = 10 ENJ
        # tokens).
        if contract_size == 1 or contract_size <= 0:
            return amount
        return amount / contract_size

    def convert_filled_to_tokens(self, contract_size: Decimal, native_qty: Decimal) -> Decimal:
        # Inverse of convert_amount_to_native - multiply contracts back into
        # tokens so persistence and PnL math see consistent units across
        # exchanges.
        if contract_size == 1 or contract_size <= 0:
            return native_qty
        return native_qty * contract_size

    def margin_mode_extra_params(self, leverage: int) -> dict[str, Any]:
        # CCXT's OKX implementation routes `set_margin_mode` through the
        # exchange's combined endpoint that requires `lever` alongside
        # `mgnMode`. Without it, OKX returns "okx setMarginMode lever should be
        # between 1 and 125" - the message means "missing required param", not
        # "value out of range".
        return {"lever": str(leverage)}

    def leverage_calls(self, leverage: int) -> list[dict[str, Any]]:
        # OKX hedge mode (long_short_mode) treats long-side and short- side
        # leverage as INDEPENDENT settings on the same symbol. A bare
        # set_leverage(4, symbol) without posSide only updates one side (CCXT's
        # default is the long side); the other side stays at the per-symbol
        # default (often 1x).
        del leverage  # value goes into the leverage call itself, not the params.
        return [{"posSide": "long"}, {"posSide": "short"}]

    def apply_post_only(self, params: dict[str, Any]) -> dict[str, Any]:
        # OKX uses `postOnly: True` in the order params, not timeInForce=GTX.
        # OKX's TIF enum doesn't include GTX; setting it would be rejected.
        out = dict(params)
        out["postOnly"] = True
        return out

    def classify_post_only_error(self, exc: Exception) -> str | None:
        # OKX returns code 51008 for "Order failed. Would have caused
        # self-trade prevention or post-only rejection" - phrasing varies
        # between API versions; we match both the code and a few message
        # variants.
        msg = str(exc).lower()
        if "51008" in msg or "post-only" in msg or "would be immediately" in msg:
            from bot.infrastructure.exchanges.profile import POST_ONLY_ERROR_WOULD_CROSS

            return POST_ONLY_ERROR_WOULD_CROSS
        return super().classify_post_only_error(exc)

    # maintenance margin
    # account/balance: ccxt's `total` is the currency's `eq` (unrealised PnL
    # included); `details[ccy].mmr` is the maintenance margin requirement for
    # that currency's cross positions.
    def maintenance_margin(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        info = balance_info(raw_balance)
        account = first_mapping(info.get("data")) if isinstance(info, Mapping) else None
        row = find_entry(account.get("details"), "ccy", settlement_currency) if account is not None else None
        return decimal_or_none(row.get("mmr")) if row is not None else None
