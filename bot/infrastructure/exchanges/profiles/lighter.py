"""Lighter (DEX) perpetual futures profile."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bot.infrastructure.exchanges.profile import (
    BaseExchangeBehaviour,
    balance_info,
    decimal_or_none,
    first_mapping,
)


@dataclass(frozen=True)
class LighterProfile(BaseExchangeBehaviour):
    name: str = "lighter"
    # Live trading via CCXT requires the signer .so loaded at the path
    # `LIGHTER_SIGNER_LIBRARY_PATH` env var points to. The factory promotes the
    # client to live; if the library isn't present at runtime, CCXT's
    # `load_account` raises a clear error.
    supports_live_ccxt: bool = True
    requires_passphrase: bool = False
    requires_user_address: bool = False
    # Auth is privateKey + accountIndex + apiKeyIndex, so demanding an
    # API_KEY/API_SECRET pair asks for something that cannot exist.
    requires_private_key: bool = True
    default_taker_fee: Decimal = Decimal("0")
    default_maker_fee: Decimal = Decimal("0")
    ticker_has_bbo: bool = False
    min_orderbook_depth: int = 1
    half_spread_bps: Decimal = Decimal("25")

    @property
    def funding_quantized(self) -> bool:
        # Lighter's API returns funding on a coarse quantized grid: a fresh
        # fetch shows ~40 distinct values across ~180 symbols, ~70% of them
        # resting on two baseline values (+9.6e-5/+3.2e-5 -> ~10.5%/3.5% APR).
        # A leg on a baseline value carries no real edge, so the
        # OpportunityFilter baseline-floor gate requires lighter legs to be
        # clearly off-baseline.
        return True

    def normalize_funding_rate_to_hourly(
        self,
        *,
        rate: Decimal,
        rate_8h: Decimal,
        csv_iv: Decimal,
    ) -> Decimal:
        # Lighter's CCXT client exposes `fundingRate` as the 8h-equivalent rate
        # even though the protocol settles funding hourly - divide by 8 to
        # recover the per-hour value. rate_8h / csv_iv are captured by the
        # protocol shape but not consulted here.
        del rate_8h, csv_iv
        return rate / Decimal(8)

    def post_only_supported(self) -> bool:
        return False

    def sanitize_client_order_id(self, raw: str) -> str:
        # Lighter's client_order_index is an INTEGER (ccxt safe_integer coerces
        # numeric strings). Derive a deterministic 31-bit id from our UUID so
        # place/cancel/lookup all resolve the same value - the HL cloid-hashing
        # pattern, integer edition.
        import hashlib

        digest = hashlib.sha256(raw.encode()).digest()
        value = int.from_bytes(digest[:4], "big") & 0x7FFFFFFF
        return str(value or 1)

    def place_order_param_key(self) -> str:
        # ccxt lighter reads unified clientOrderId (int-coerced) on create.
        return "clientOrderId"

    def lookup_order_param_key(self) -> str:
        # cancel_order accepts the same unified name; there is no fetch_order
        # on this venue (open-orders scan instead).
        return "clientOrderId"

    def inject_position_side(
        self,
        *,
        side: str,
        reduce_only: bool,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        # No hedge-mode sides on lighter. The injected zeros disable the
        # integrator (builder) fee fields the sign glue reads unconditionally -
        # without them create_order KeyErrors when builderFee is off (see
        # merge_ccxt_config).
        return {
            **params,
            "integrator_account_index": 0,
            "integrator_taker_fee": 0,
            "integrator_maker_fee": 0,
        }

    def margin_mode_extra_params(self, leverage: int) -> dict[str, Any]:
        return {"leverage": leverage}

    def leverage_calls(self, leverage: int) -> list[dict[str, Any]]:
        # ccxt lighter setLeverage demands an explicit marginMode param. The
        # gateway substitutes the per-market resolved mode here (see
        # resolve_margin_mode below).
        return [{"marginMode": "cross"}]

    def resolve_margin_mode(self, requested: str, market: Mapping[str, Any] | None) -> str:
        if market is None:
            return requested
        info = market.get("info")
        config = info.get("market_config") if isinstance(info, Mapping) else None
        mode = config.get("market_margin_mode") if isinstance(config, Mapping) else None
        if mode is not None and int(mode) == 1:
            return "isolated"
        return requested

    def market_order_requires_price(self) -> bool:
        # Lighter has no native MARKET type: ccxt requires a price and sends an
        # aggressive IOC limit (HL semantics). Use cases already provide
        # limit_price as the max-cross bound on MARKET requests.
        return True

    def position_fill_resolution(self) -> Any:
        # No fetch_order on lighter: sendTx returns a tx hash, not an order
        # object (create comes back id=None). Fills resolve the phemex way -
        # confirm via signed position delta, price via the avg-entry blend /
        # trades chase (99e2562 machinery).
        from bot.infrastructure.exchanges.profile import PositionFillResolution

        return PositionFillResolution(
            confirm_budget_sec=20,
            price_budget_sec=90,
            poll_interval_sec=1,
        )

    def merge_ccxt_config(
        self,
        base: dict[str, Any],
        env: Mapping[str, str],
        mode: Any,
    ) -> dict[str, Any]:
        # mode-aware var prefix mirrors the convention in `credentials_for`:
        # LIGHTER_* for live, LIGHTER_TESTNET_* for testnet.
        from bot.application.trading_mode import TradingMode

        suffix = "_TESTNET" if mode is TradingMode.TESTNET else ""

        # CCXT >= 4.5.50 auth model: the top-level `privateKey` credential now
        # means the L1 WALLET key, which ccxt uses to REGISTER a fresh API key
        # on-chain (change_pubkey). The bot must never hold the master wallet
        # key (aster/HL separation), so we run the other supported path
        # instead: pre-seed the UI-created API private key into the NESTED
        # `options.auths[account][apiKeyIndex]` slot - `load_account` then uses
        # it directly with the signer .so and no L1 key is ever needed.
        base.pop("apiKey", None)
        base.pop("secret", None)
        # ccxt gates the signer pre-load (load_markets -> fetch_currencies ->
        # pre_load_lighter_library) on "credentials present".
        base["privateKey"] = "0x" + "00" * 32

        account_index = env.get(f"LIGHTER{suffix}_ACCOUNT_INDEX", "0")
        api_key_index = env.get(f"LIGHTER{suffix}_API_KEY_INDEX", "0")
        opts = base.setdefault("options", {})
        opts["chainId"] = int(env.get(f"LIGHTER{suffix}_CHAIN_ID", "304"))
        opts["accountIndex"] = int(account_index)
        opts["apiKeyIndex"] = int(api_key_index)
        opts["libraryPath"] = env.get(f"LIGHTER{suffix}_SIGNER_LIBRARY_PATH", "")
        # ccxt's default builderFee=True silently APPROVES a 10bps integrator
        # fee to ccxt's own builder account (718718) on a zero-fee venue - and
        # its auto-approval failure path then flips builderFee off mid-flight
        # while the sign glue still expects the integrator keys (KeyError). Off
        # deliberately; the per-order zero-integrator params ride in via
        # inject_position_side.
        opts["builderFee"] = False
        opts["auths"] = {
            account_index: {
                api_key_index: {
                    "signer": None,
                    "lighterPrivateKey": env.get(f"LIGHTER{suffix}_PRIVATE_KEY", "") or None,
                    "deadline": None,
                    "token": None,
                }
            }
        }
        return base

    def settlement_currency(self) -> str:
        """USDC - lighter's perps are USDC-margined end to end."""
        return "USDC"

    async def fetch_funding_page(self, client: Any, *, ccxt_symbol: str, since_ms: int, limit: int) -> list[Any]:
        """lighter's funding, from the endpoint ccxt maps but never wires."""
        market = client.market(ccxt_symbol)
        market_id = (market.get("info") or {}).get("market_id", market.get("id"))
        account_index = (client.options or {}).get("accountIndex")
        if account_index is None:  # pragma: no cover - the factory always sets it
            raise RuntimeError("lighter client has no accountIndex; cannot read position funding")
        response = await client.private_get_positionfunding(
            {
                "account_index": int(str(account_index)),
                "market_id": int(market_id),
                # The endpoint caps at 100 and pages by cursor; the gateway's
                # loop pages by advancing `start_timestamp`, which this maps
                # onto.
                "limit": max(1, min(int(limit), 100)),
                "start_timestamp": int(since_ms // 1000),
            }
        )
        rows = (response or {}).get("position_fundings") or []
        return [
            {
                "timestamp": int(row["timestamp"]) * 1000,
                "id": row.get("funding_id"),
                "amount": row.get("change"),
            }
            for row in rows
            if isinstance(row, dict) and row.get("timestamp") is not None
        ]

    def to_ccxt_symbol(self, bot_symbol: str) -> str:
        # Lighter perps settle in USDC, not USDT: 'BTCUSDT' -> 'BTC/USDC:USDC'.
        # The data_daemon normalises Lighter's native USDC symbols to the
        # canonical '...USDT' form on write; this reverses that for the CCXT
        # public-quote path.
        if bot_symbol.endswith("USDT"):
            return f"{bot_symbol[:-4]}/USDC:USDC"
        return bot_symbol  # pragma: no cover - non-USDT-perp passthrough

    def from_ccxt_symbol(self, ccxt_symbol: str) -> str:
        # Inverse of to_ccxt_symbol: '0G/USDC:USDC' -> '0GUSDT'. The bot's
        # canonical symbol is always '{base}USDT' regardless of the venue's
        # settle currency, matching the data_daemon's normalisation.
        pair = ccxt_symbol.split(":", 1)[0] if ":" in ccxt_symbol else ccxt_symbol
        base = pair.split("/")[0] if "/" in pair else pair
        return f"{base}USDT"

    # account equity / maintenance
    # ccxt's `total` is the account's `collateral`, with each position's
    # `unrealized_pnl` kept on the position rows.
    def _account(self, raw_balance: Mapping[str, Any]) -> Mapping[str, Any] | None:
        info = balance_info(raw_balance)
        return first_mapping(info.get("accounts")) if isinstance(info, Mapping) else None

    def account_equity(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        del settlement_currency  # USDC-only account
        account = self._account(raw_balance)
        if account is None:
            return None
        collateral = decimal_or_none(account.get("collateral"))
        if collateral is None:
            return None
        positions = account.get("positions")
        upnl = Decimal(0)
        for row in positions if isinstance(positions, list) else []:
            if isinstance(row, Mapping):
                upnl += decimal_or_none(row.get("unrealized_pnl")) or Decimal(0)
        return collateral + upnl

    def maintenance_margin(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        del settlement_currency
        account = self._account(raw_balance)
        return decimal_or_none(account.get("cross_maintenance_margin_requirement")) if account is not None else None
