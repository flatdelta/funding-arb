"""ExchangeProfile - single Protocol that captures everything bot/backtester infrastructure needs to
know about a specific venue.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, Protocol

from shared.ccxt_attribution import apply_attribution_switch
from shared.venues import descriptor_for


if TYPE_CHECKING:
    from dataclasses import dataclass

    from bot.application.ports.exchange_gateway import ExchangeGateway
    from bot.application.ports.symbol_filters import SymbolFiltersProvider
    from bot.application.trading_mode import TradingMode
    from bot.domain.value_objects.symbol import Exchange
    from bot.infrastructure.exchanges.aster_v3.api import AsterV3Api
else:
    from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PositionFillResolution:
    """Budgets for resolving MARKET fills via ``fetch_positions`` deltas."""

    confirm_budget_sec: float = 15.0
    price_budget_sec: float = 90.0
    poll_interval_sec: float = 1.0


@dataclass(frozen=True, slots=True)
class GatewayBuildContext:
    """Dependencies any profile's `build_real_gateway` may consult."""

    exchange: Exchange
    mode: TradingMode
    symbol_filters: SymbolFiltersProvider
    aster_api: AsterV3Api | None


@dataclass(frozen=True, slots=True)
class FilterBootstrapContext:
    """Dependencies any profile's `bootstrap_symbol_filters` may consult."""

    exchange: Exchange
    aster_api: AsterV3Api | None
    aster_loader: object  # AsterSymbolFiltersLoader (avoid import cycle)
    ccxt_loader: object  # CcxtSymbolFiltersLoader (avoid import cycle)


class ExchangeProfile(Protocol):
    """Per-venue knowledge consolidated behind a single Protocol."""

    # Identity
    name: str
    # Coarse classification - "cex" means a centralised exchange whose
    # funding-rate cadence behaviour is governed by `_normalize_cex`'s
    # 1h-pre-scan in the rate repository; "dex" routes through the profile's
    # `normalize_funding_rate_to_hourly`. The parquet repo and any future "is
    # this a CEX leg?" consumer reads this rather than hardcoding `["binance",
    # "okx"]`.
    category: Literal["cex", "dex"]

    # Transport
    # CCXT class id (e.g. "binanceusdm"); None means the venue uses a native
    # (non-CCXT) adapter - Aster v3, Hyperliquid /info endpoint.
    ccxt_class_id: str | None
    is_dex: bool
    # Whether `bot.infrastructure.exchanges.ccxt_factory.build_ccxt_client` can
    # construct a *live-trading* client for this venue. Lighter sets False -
    # the venue has CCXT public-quotes support but live trading needs a custom
    # signer adapter.
    supports_live_ccxt: bool

    # Credentials
    # OKX needs an API passphrase in addition to key+secret.
    requires_passphrase: bool
    # Aster's V3 signer pattern needs a user wallet address + agent wallet
    # address + agent private key instead of API key+secret.
    requires_user_address: bool
    # Lighter signs with a private key and two indices instead of any
    # key/secret pair.
    requires_private_key: bool

    # Funding
    # `None` means "interval is API-resolved" (most CEXes); a positive integer
    # means "protocol-fixed at this many hours" (Lighter=1, Hyperliquid=1).
    fixed_funding_interval_hours: int | None
    # True when the venue reports funding on a coarse quantized grid (lighter:
    # most symbols rest on 1-2 baseline values), making a leg's funding a
    # low-resolution signal. The OpportunityFilter baseline-floor gate reads
    # this to require such legs to be clearly off-baseline.
    funding_quantized: bool
    default_taker_fee: Decimal
    default_maker_fee: Decimal

    # Quote source
    # `False` means `fetch_ticker` never carries bid/ask on this venue, so
    # quote callers should go straight to the orderbook (Aster).
    ticker_has_bbo: bool
    # Minimum orderbook depth to request - `1` for venues that provide tight
    # top-of-book; higher values for venues whose top page can be malformed at
    # depth=1 (Aster).
    min_orderbook_depth: int

    # Top-of-book bid/ask half-spread in basis points. Used by
    # `pair_stats_query` to compute pessimistic taker-fill basis when
    # `pessimistic_basis_enabled` is set on FilterConfig: the long leg's ask =
    # mid * (1 + bps * factor / 10000) and the short leg's bid = mid * (1 - bps
    # * factor / 10000).
    half_spread_bps: Decimal

    # Behaviour: client construction
    def settlement_currency(self) -> str: ...
    def default_exchange_type(self) -> str: ...
    # Behaviour: account equity / maintenance
    def account_equity(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None: ...
    def maintenance_margin(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None: ...
    def configure_for_testnet(self, client: Any) -> None: ...
    def merge_ccxt_config(
        self,
        base: dict[str, Any],
        env: Mapping[str, str],
        mode: Any,
    ) -> dict[str, Any]: ...

    # Behaviour: client order id
    def sanitize_client_order_id(self, raw: str) -> str: ...
    def place_order_param_key(self) -> str: ...
    def lookup_order_param_key(self) -> str: ...
    def lookup_order_id_placeholder(self) -> str | None: ...

    # Behaviour: order placement
    def inject_position_side(
        self,
        *,
        side: str,
        reduce_only: bool,
        params: dict[str, Any],
    ) -> dict[str, Any]: ...
    def extra_fetch_order_params(self) -> dict[str, Any]: ...
    def market_order_requires_price(self) -> bool: ...
    def market_cross_bound(self) -> Decimal: ...
    def convert_amount_to_native(self, contract_size: Decimal, amount: Decimal) -> Decimal: ...
    def convert_filled_to_tokens(self, contract_size: Decimal, native_qty: Decimal) -> Decimal: ...

    # Behaviour - leverage / margin
    def margin_mode_call_supported(self) -> bool: ...
    def margin_mode_extra_params(self, leverage: int) -> dict[str, Any]: ...
    def leverage_calls(self, leverage: int) -> list[dict[str, Any]]: ...
    def resolve_margin_mode(self, requested: str, market: Mapping[str, Any] | None) -> str: ...
    def classify_leverage_error(self, exc: Exception) -> str | None: ...

    # Behaviour: fill resolution
    def position_fill_resolution(self) -> PositionFillResolution | None: ...

    # Behaviour: funding-rate normalisation (DEX-side)
    def normalize_funding_rate_to_hourly(
        self,
        *,
        rate: Decimal,
        rate_8h: Decimal,
        csv_iv: Decimal,
    ) -> Decimal: ...

    # Behaviour: realised-funding sign normalisation (CEX/CCXT)
    # CCXT's `fetch_funding_history` does not report the funding `amount` with
    # a uniform sign across venues. The live gateway sums `amount` and treats
    # positive as *received*; this method maps a venue's raw summed amount into
    # that convention.
    def funding_received_from_amount(self, amount: Decimal) -> Decimal: ...

    # Behaviour: funding-history page size
    # How many rows to ask for per `fetch_funding_history` call. Venues differ,
    # and asking for more than a venue allows can return less - see the base
    # implementation.
    def funding_history_page_limit(self) -> int: ...
    async def fetch_funding_page(self, client: Any, *, ccxt_symbol: str, since_ms: int, limit: int) -> list[Any]: ...

    # Behaviour: symbol translation
    def to_ccxt_symbol(self, bot_symbol: str) -> str: ...
    def from_ccxt_symbol(self, ccxt_symbol: str) -> str: ...

    # Routes TESTNET/LIVE traffic to the venue-appropriate adapter. Default
    # impl on the base class returns CcxtLiveGateway (Binance/OKX/ Lighter live
    # path).
    def build_real_gateway(self, ctx: GatewayBuildContext) -> ExchangeGateway: ...

    # Loads per-venue symbol filters during startup. Default impl uses the CCXT
    # `load_markets` path against the venue's class.
    async def bootstrap_symbol_filters(
        self,
        ctx: FilterBootstrapContext,
    ) -> object | None: ...

    # Builds a public-only client for load_markets / tradability / symbol
    # filters / dry_run quotes. Default builds a CCXT client from
    # `ccxt_class_id` (None when the venue has no ccxt class).
    def make_metadata_client(self) -> object | None: ...

    def post_only_supported(self) -> bool: ...
    def apply_post_only(self, params: dict[str, Any]) -> dict[str, Any]: ...
    # `apply_time_in_force` - venue-specific encoding of an explicit
    #   time-in-force on a LIMIT order.
    #   Default: `timeInForce=<IOC|FOK>`, which ccxt maps natively on
    #   binance/bybit/okx/gate/kucoin/bitget/bingx/mexc/htx/lighter.
    #   Phemex overrides: its enum is `ImmediateOrCancel` / `FillOrKill`.
    def apply_time_in_force(self, params: dict[str, Any], time_in_force: str) -> dict[str, Any]: ...
    def default_maker_offset_bps(self) -> Decimal: ...
    def default_maker_timeout_sec(self) -> int: ...
    def classify_post_only_error(self, exc: Exception) -> str | None: ...


# Sentinel returned by classify_leverage_error when Binance TradFi-Perps
# rejects an order due to missing user agreement (-4411 / "tradfi-perps
# agreement"). Live gateway maps this to a clean SetLeverageResult error and
# instructs the operator to add the symbol to the blacklist.
LEVERAGE_ERROR_TRADFI_PERPS_AGREEMENT_REQUIRED = "tradfi_perps_agreement_required"

# Sentinel returned by classify_post_only_error when the venue rejects a
# post-only LIMIT order because it would cross the spread.
POST_ONLY_ERROR_WOULD_CROSS = "would_cross"


class BaseExchangeBehaviour:
    """Default behaviour: Binance USD-M perpetual semantics."""

    # Venues that sign with a private key and indices rather than any
    # key/secret pair. Declared here so every profile inherits the common
    # answer and only the exception says otherwise.
    requires_private_key: bool = False

    # Cross-context facts, sourced from the shared VenueDescriptor
    # `ccxt_class_id`, `is_dex` and `fixed_funding_interval_hours` are also
    # consumed by the data daemon and treasury.
    name: str

    @property
    def category(self) -> Literal["cex", "dex"]:
        return "dex" if descriptor_for(self.name).is_dex else "cex"

    @property
    def ccxt_class_id(self) -> str | None:
        return descriptor_for(self.name).ccxt_class_id

    @property
    def is_dex(self) -> bool:
        return descriptor_for(self.name).is_dex

    @property
    def fixed_funding_interval_hours(self) -> int | None:
        return descriptor_for(self.name).fixed_funding_interval_hours

    @property
    def funding_quantized(self) -> bool:
        # Most venues report continuous funding; only quantized-grid venues
        # (lighter) override this to True. Bot-strategy fact - deliberately not
        # in the shared cross-context descriptor (daemon/treasury don't need
        # it).
        return False

    # Behaviour: client construction
    def settlement_currency(self) -> str:
        """Currency the venue denominates account equity in."""
        return "USDT"

    def default_exchange_type(self) -> str:
        return "future"

    # Behaviour: account equity / maintenance
    def account_equity(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        """The venue's own equity for the settlement currency, unrealised PnL included - or None when
        ccxt's ``total`` already is that.
        """
        del raw_balance, settlement_currency
        return None

    def maintenance_margin(self, raw_balance: Mapping[str, Any], *, settlement_currency: str) -> Decimal | None:
        """Maintenance margin the venue currently requires of the account, in the venue's own
        arithmetic (tiers included) - None when the venue does not report it and the model must fall
        back to a rate.
        """
        del raw_balance, settlement_currency
        return None

    def configure_for_testnet(self, client: Any) -> None:
        # Default: enable CCXT's unified sandbox/demo flag. Each CEX routes
        # this differently internally - Binance exposes `enable_demo_trading`,
        # OKX adds the simulated-trading header, Aster doesn't support it.
        client.set_sandbox_mode(True)

    def merge_ccxt_config(
        self,
        base: dict[str, Any],
        env: Mapping[str, str],
        mode: Any,
    ) -> dict[str, Any]:
        """Apply venue-specific extras to the CCXT client config."""
        return base

    # Behaviour: client order id
    def sanitize_client_order_id(self, raw: str) -> str:
        # Binance/Aster accept dashes + 36 chars - UUID strings work as-is.
        return raw

    def place_order_param_key(self) -> str:
        # CCXT's create_order param name carrying our client order id.
        # Binance/Aster: `newClientOrderId`.
        return "newClientOrderId"

    def lookup_order_param_key(self) -> str:
        # CCXT's fetch_order/cancel_order param for "find by client id".
        # Binance/Aster: `origClientOrderId`.
        return "origClientOrderId"

    def lookup_order_id_placeholder(self) -> str | None:
        # The `id` value passed to ccxt fetch_order on client-id-only lookups.
        # Most venues tolerate None; BingX overrides to "" - its query endpoint
        # 109400-rejects a literal `orderId=None` that ccxt otherwise
        # serialises into the signed request.
        return None

    # Behaviour: order placement
    def inject_position_side(
        self,
        *,
        side: str,
        reduce_only: bool,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        # One-way mode (Binance/Aster) - no posSide needed. OKX overrides to
        # inject {"posSide": "long" | "short"}.
        return params

    def extra_fetch_order_params(self) -> dict[str, Any]:
        # Venue-specific params for fetch_order. Bybit overrides to add
        # {"acknowledged": True} - required by CCXT bybit since its fetchOrder
        # only sees the last 500 orders of any status and warns until the
        # caller acknowledges that.
        return {}

    def market_cross_bound(self) -> Decimal:
        """How far through the book a synthetic market order may reach."""
        return Decimal("0.05")

    def market_order_requires_price(self) -> bool:
        # Whether the venue's create_order demands a price even for MARKET
        # (lighter: no native market type - ccxt sends an aggressive IOC limit,
        # HL semantics). The gateway then passes request.limit_price (the
        # max-cross bound use cases already compute) instead of None.
        return False

    def convert_amount_to_native(self, contract_size: Decimal, amount: Decimal) -> Decimal:
        # Binance/Aster trade in token-units 1:1 with contracts; the
        # contract_size argument is unused. OKX overrides to divide.
        return amount

    def convert_filled_to_tokens(self, contract_size: Decimal, native_qty: Decimal) -> Decimal:
        # Inverse of convert_amount_to_native - Binance/Aster identity, OKX
        # multiplies by the per-symbol contract_size.
        return native_qty

    # Behaviour - leverage / margin
    def margin_mode_call_supported(self) -> bool:
        # Whether the venue has a meaningful standalone set_margin_mode call.
        # MEXC overrides to False: its margin mode is carried per order
        # (`openType`, ccxt defaults to cross) and per leverage call; ccxt's
        # mexc set_margin_mode maps to the switch-leverage endpoint which
        # demands a positionId/direction and would reject a plain pre-open call
        # - failing the whole SetLeverage step for nothing.
        return True

    def margin_mode_extra_params(self, leverage: int) -> dict[str, Any]:
        # Binance accepts `set_margin_mode(mode, symbol)` with no extras. OKX
        # overrides to inject {"lever": str(leverage)} (mandatory).
        return {}

    def leverage_calls(self, leverage: int) -> list[dict[str, Any]]:
        # Binance/Aster: one call covers both directions on the symbol. OKX
        # hedge mode: long-side and short-side leverage are tracked
        # independently - set_leverage must be called twice with posSide.
        return [{}]

    def resolve_margin_mode(self, requested: str, market: Mapping[str, Any] | None) -> str:
        # Default: the requested mode is valid on every market. Venues with
        # per-market mode restrictions (lighter's isolated-only markets)
        # override to read the market metadata - sending an unsupported mode
        # there fails silently at the venue (sendTx accepts the doomed tx) and
        # every subsequent order dies.
        del market
        return requested

    def classify_leverage_error(
        self, exc: Exception
    ) -> str | None:  # pragma: no cover - default impl; venues override
        # Default: don't recognise any error as a stable identifier. Binance
        # overrides to map -4411 -> tradfi_perps_agreement_required so the live
        # gateway can refuse the symbol cleanly instead of leaving the long leg
        # dangling.
        return None

    # Behaviour: fill resolution
    def position_fill_resolution(self) -> PositionFillResolution | None:
        # Default: the venue's order queries reflect fills promptly, the
        # regular fill-poll suffices. Phemex overrides with budgets - its
        # api-data warehouse lags FILLED orders 30-70s while positions update
        # in ~2-3s.
        return None

    # Behaviour: funding-rate normalisation (DEX-side)
    def normalize_funding_rate_to_hourly(
        self,
        *,
        rate: Decimal,
        rate_8h: Decimal,
        csv_iv: Decimal,
    ) -> Decimal:
        # Default DEX path: divide the per-period rate by the funding interval
        # recorded with the row. csv_iv is set per-row by the data_daemon,
        # capturing per-symbol cadence variation that the profile's
        # protocol-fixed value can't express. Falls back to 8h when the daemon
        # couldn't resolve an interval (data anomaly).
        iv = csv_iv if csv_iv > 0 else Decimal(8)
        return rate / iv

    # Behaviour: realised-funding sign normalisation (CEX/CCXT)
    def funding_history_page_limit(self) -> int:
        """Rows to request per funding-history page."""
        return 100

    async def fetch_funding_page(self, client: Any, *, ccxt_symbol: str, since_ms: int, limit: int) -> list[Any]:
        """One page of funding payments, in ccxt's shape."""
        page: list[Any] = await client.fetch_funding_history(ccxt_symbol, since=since_ms, limit=limit)
        return page

    def funding_received_from_amount(self, amount: Decimal) -> Decimal:
        """Map ccxt's summed funding `amount` to our *received* convention (positive = credited to the
        account).
        """
        return amount

    # Behaviour: symbol translation
    def to_ccxt_symbol(self, bot_symbol: str) -> str:
        # Default: USDT-margined perp. 'BTCUSDT' -> 'BTC/USDT:USDT'.
        if bot_symbol.endswith("USDT"):
            return f"{bot_symbol[:-4]}/USDT:USDT"
        return bot_symbol  # pragma: no cover - non-USDT-perp passthrough

    def from_ccxt_symbol(self, ccxt_symbol: str) -> str:
        # Default: 'BTC/USDT:USDT' -> 'BTCUSDT'. Lighter overrides - its
        # USDC-settled symbols normalise to the canonical USDT form.
        pair = ccxt_symbol.split(":", 1)[0] if ":" in ccxt_symbol else ccxt_symbol
        return pair.replace("/", "")

    def post_only_supported(self) -> bool:
        # Default: post-only is supported. Binance/Aster (Binance fork) support
        # TIF=GTX natively.
        return True

    def apply_post_only(self, params: dict[str, Any]) -> dict[str, Any]:
        # Default shape (Binance USD-M / Aster Binance-fork): post-only is
        # encoded as `timeInForce=GTX`. OKX overrides to set `postOnly`.
        out = dict(params)
        out["timeInForce"] = "GTX"
        return out

    def apply_time_in_force(self, params: dict[str, Any], time_in_force: str) -> dict[str, Any]:
        # ccxt's unified `timeInForce` param.
        out = dict(params)
        out["timeInForce"] = time_in_force
        return out

    def default_maker_offset_bps(self) -> Decimal:
        return Decimal("1")

    def default_maker_timeout_sec(self) -> int:
        return 30

    def classify_post_only_error(self, exc: Exception) -> str | None:
        # Default: best-effort string match for Binance/Aster post-only- cross
        # rejections. Binance returns code -2010 with the message "Order would
        # immediately match and take"; Aster (Binance fork) uses the same
        # code/message.
        msg = str(exc).lower()
        if "would immediately match" in msg or "-2010" in msg:
            return POST_ONLY_ERROR_WOULD_CROSS
        return None

    def build_real_gateway(self, ctx: GatewayBuildContext) -> ExchangeGateway:
        """Default - CCXT path. Binance/OKX/Lighter (live, post-E.2 signer wiring) all flow through
        here.
        """
        from bot.infrastructure.exchanges.ccxt_factory import build_ccxt_client
        from bot.infrastructure.exchanges.ccxt_live_gateway import CcxtLiveGateway

        client = build_ccxt_client(ctx.exchange, ctx.mode)
        return CcxtLiveGateway(
            exchange=ctx.exchange,
            client=client,
            settlement_currency=self.settlement_currency(),
        )

    def make_metadata_client(self) -> object | None:
        """Construct a CCXT client suitable for public-only metadata reads (`load_markets`, tradability
        checks, symbol-filter prefetch).
        """
        ccxt_id = self.ccxt_class_id
        if (
            ccxt_id is None
        ):  # pragma: no cover - no current profile has ccxt_class_id=None; defensive for future no-CCXT venue
            return None
        import ccxt.async_support as ccxt_async_mod

        client: object = getattr(ccxt_async_mod, ccxt_id)({"enableRateLimit": True})
        apply_attribution_switch(client)
        return client

    async def bootstrap_symbol_filters(
        self,
        ctx: FilterBootstrapContext,
    ) -> object | None:
        """Default - CCXT `load_markets` path."""
        client = self.make_metadata_client()
        if client is None:  # pragma: no cover - no-CCXT venue; covered by make_metadata_client's defensive branch
            return None
        try:
            await ctx.ccxt_loader.load(ctx.exchange, client)  # type: ignore[attr-defined]
        except Exception:
            await client.close()  # type: ignore[attr-defined]
            raise
        return client


# Balance-info helpers for the equity / maintenance hooks
# Every venue nests its account object differently; these keep the profile
# overrides to one line of shape each and make a missing field a None, never an
# exception - a balance read must not fail because the venue added or dropped a
# key.


def balance_info(raw_balance: Mapping[str, Any]) -> Any:
    """The venue's raw response as ccxt attached it under ``info``."""
    return raw_balance.get("info") if isinstance(raw_balance, Mapping) else None


def decimal_or_none(value: Any) -> Decimal | None:
    """A Decimal from a venue number, None for absent or empty ("" is what bybit sends for a field it
    does not populate).
    """
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except ArithmeticError, ValueError:
        return None


def find_entry(entries: Any, key: str, wanted: str) -> Mapping[str, Any] | None:
    """First mapping in a venue list whose ``key`` names ``wanted`` (case-insensitive) - the
    per-currency row of a multi-asset answer.
    """
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if isinstance(entry, Mapping) and str(entry.get(key, "")).upper() == wanted.upper():
            return entry
    return None


def first_mapping(entries: Any) -> Mapping[str, Any] | None:
    """The account object whether the venue sends it bare or wrapped in a one-element list (gate wraps;
    ccxt keeps the wrapping under ``info``).
    """
    if isinstance(entries, Mapping):
        return entries
    if isinstance(entries, list) and entries and isinstance(entries[0], Mapping):
        return entries[0]
    return None
