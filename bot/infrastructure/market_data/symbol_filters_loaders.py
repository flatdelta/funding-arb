"""Loaders - populate SymbolFiltersProvider from live exchange metadata."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog

from bot.application.ports.symbol_filters import SymbolFiltersProvider
from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.domain.value_objects.symbol_filters import SymbolFilters
from bot.infrastructure.exchanges.aster_v3.api import AsterV3Api
from bot.infrastructure.exchanges.ccxt_translation import from_ccxt_symbol
from bot.infrastructure.exchanges.profiles import (
    try_profile_for as _try_profile_for,
)
from bot.infrastructure.exchanges.tradfi_blacklist import (
    TradfiBlacklist,
    default_tradfi_blacklist,
)
from bot.infrastructure.market_data.market_stability import MarketListStabilityRegistry


logger = structlog.get_logger("bot.market_data.symbol_filters")


# Default refresh cadence for symbol filters - same as CcxtTradabilityChecker
# so the two background-refresh paths run on matching intervals. Hourly is
# conservative: filter changes are rare, but the cost of a refresh is one HTTP
# round-trip per loader, so faster cadence is fine if we ever need it.
_DEFAULT_REFRESH_INTERVAL = timedelta(hours=1)


def _to_decimal(value: Any) -> Decimal:
    """Safely convert any JSON-ish numeric to Decimal. Returns 0 on failure."""
    if value is None:  # pragma: no cover - None-coalescing guard
        return Decimal(0)
    try:
        return Decimal(str(value))
    except InvalidOperation, ValueError, TypeError:  # pragma: no cover - guard for malformed CCXT/Aster numeric
        return Decimal(0)


# CCXT - Binance, OKX


class CrossVenueGates:
    """Every rule that must hold on every venue's symbols, whoever loads them."""

    def __init__(self, tradfi: TradfiBlacklist | None = None) -> None:
        self._tradfi = tradfi if tradfi is not None else default_tradfi_blacklist()

    def refresh(self) -> None:
        """Pick up operator edits (cheap mtime check) - called by every loader at the top of each load,
        so a ban lands within one refresh interval on every venue at once.
        """
        self._tradfi.maybe_reload()

    def tradable(self, bot_symbol: str, *, venue_says: bool) -> bool:
        """The venue's own verdict, narrowed by every cross-venue rule."""
        if bot_symbol in self._tradfi:
            return False
        return venue_says


class CcxtSymbolFiltersLoader:
    """Populates SymbolFiltersProvider from a CCXT async client."""

    def __init__(
        self,
        provider: SymbolFiltersProvider,
        refresh_interval: timedelta = _DEFAULT_REFRESH_INTERVAL,
        gates: CrossVenueGates | None = None,
        stability: MarketListStabilityRegistry | None = None,
    ) -> None:
        self._provider = provider
        self._refresh_interval = refresh_interval
        # Cross-venue rules (TradFi blacklist et al.) live behind one object
        # shared by every loader - see CrossVenueGates.
        self._gates = gates if gates is not None else CrossVenueGates()
        # Venue-collapse detector; one instance shared by every loader, same
        # rule as gates. None = reporting disabled (unit tests that don't care
        # about stability).
        self._stability = stability
        # Per-exchange book-keeping for periodic refresh. Keyed by exchange
        # name (str) rather than Exchange to avoid issues if any caller ever
        # passes a brand-new Exchange instance.
        self._clients: dict[str, tuple[Exchange, Any]] = {}
        self._last_load: dict[str, datetime] = {}

    async def load(self, exchange: Exchange, client: Any) -> int:
        """Call load_markets() and register filters. Returns count loaded."""
        try:
            markets = await client.load_markets()
        except Exception as exc:
            logger.warning(
                "ccxt_load_markets_failed",
                exchange=exchange.name,
                exc_type=type(exc).__name__,
                error=repr(exc)[:200],
            )
            return 0

        # Pick up any operator edits to the cross-venue rule files before
        # re-applying them below (cheap mtime check; no-op when unchanged).
        self._gates.refresh()

        dropped = self._provider.unregister_exchange(exchange)

        # Symbol normalisation is venue-specific: most venues' CCXT symbols are
        # USDT-quoted, but Lighter settles in USDC. The profile's
        # from_ccxt_symbol collapses both to the canonical '{base}USDT'.
        profile = _try_profile_for(exchange)

        count = 0
        skipped_unknown_step = 0
        not_tradable_count = 0
        for ccxt_symbol, market in markets.items():
            if not isinstance(market, dict):  # pragma: no cover - per-market shape guard
                continue
            if not market.get("contract"):
                continue

            if profile is not None:
                bot_symbol = profile.from_ccxt_symbol(ccxt_symbol)
            else:  # pragma: no cover - every configured venue has a registered profile
                bot_symbol = from_ccxt_symbol(ccxt_symbol)
            if not bot_symbol or bot_symbol == "UNKNOWN":  # pragma: no cover - non-USDT-perp passthrough
                continue

            precision = market.get("precision") or {}
            limits = market.get("limits") or {}
            amount_limit = limits.get("amount") or {}
            cost_limit = limits.get("cost") or {}

            # CCXT's `precision.amount` and `limits.amount.min` are in the
            # venue's NATIVE unit - CONTRACTS for OKX, tokens for Binance. On
            # OKX, 1 contract = `contractSize` tokens (SAHARA/USDT:USDT -> 10,
            # BTC/USDT:USDT -> 0.01, etc.), so the token-unit step is
            # `precision.amount * contractSize`.
            contract_size = _to_decimal(market.get("contractSize"))
            unit_scale = contract_size if contract_size > 0 else Decimal(1)
            step_tokens = _to_decimal(precision.get("amount")) * unit_scale
            min_qty_tokens = _to_decimal(amount_limit.get("min")) * unit_scale
            # limits.amount.max is in the venue's native unit (contracts on
            # OKX, tokens on Binance) -> scale to tokens like min/step. 0 when
            # CCXT reports no upper bound. combine_restrictive folds this with
            # the other leg by min-nonzero so the binding cap wins.
            max_qty_tokens = _to_decimal(amount_limit.get("max")) * unit_scale

            # Tradability: CCXT normalises Binance's `info.status` and OKX's
            # `info.state` into the unified `active` field. True iff the
            # exchange currently accepts orders against this perp.
            active = market.get("active")
            tradable = bool(active) if active is not None else False

            # TradFi blacklist. Equity perps (TSM, NVDA, MSTR, etc.) are
            # reported with active=True by CCXT but reject orders with code
            # -4411 unless the user has signed the TradFi-Perps agreement on
            # Binance.
            tradable = self._gates.tradable(str(bot_symbol), venue_says=tradable)
            if not tradable:
                not_tradable_count += 1

            filters = SymbolFilters(
                min_qty=min_qty_tokens,
                step_size=step_tokens,
                max_qty=max_qty_tokens,
                min_notional=_to_decimal(cost_limit.get("min")),
                price_tick=_to_decimal(precision.get("price")),
                tradable=tradable,
            )

            # Symmetric with the Aster v2 fix: don't register entries with no
            # precision constraint.
            #
            # Why this matters even more on Binance/OKX than on Aster:
            #
            #   Binance's failure mode for MARKET is SILENT - the
            #   exchange truncates to step boundary and fills the
            #   truncated quantity. The bot then thinks it filled
            #   54151.62454... when it actually filled 54151.0 - leg
            #   sizes diverge from the requested-and-stored value, the
            #   delta-neutral hedge becomes asymmetric, funding
            #   accruals on the two legs use different position sizes,
            #   and we don't notice until reconciliation hours later.
            if filters.step_size <= 0:
                skipped_unknown_step += 1
                log = logger.debug if market.get("inverse") else logger.warning
                log(
                    "symbol_filters_skipped_unknown_step",
                    exchange=exchange.name,
                    symbol=bot_symbol,
                    reason="precision.amount=0 - CCXT did not report a step size",
                )
                continue

            self._provider.register(exchange, Symbol(bot_symbol), filters)
            count += 1

        # Track for refresh
        self._clients[exchange.name] = (exchange, client)
        self._last_load[exchange.name] = datetime.now(UTC)

        if self._stability is not None:
            self._stability.report_load(exchange.name, previous_count=dropped, new_count=count)
        logger.info(
            "symbol_filters_loaded",
            source="ccxt",
            exchange=exchange.name,
            count=count,
            dropped_on_refresh=dropped,
            skipped_unknown_step=skipped_unknown_step,
            not_tradable=not_tradable_count,
        )
        return count

    async def maybe_refresh(self) -> None:
        """Reload any exchange whose last load is older than refresh_interval."""
        now = datetime.now(UTC)
        for exch_name, (exchange, client) in list(self._clients.items()):
            last = self._last_load.get(exch_name)
            if last is not None and (now - last) < self._refresh_interval:  # pragma: no cover - cache-window skip
                continue
            await self.load(exchange, client)


# Aster V3


class AsterSymbolFiltersLoader:
    """Populates SymbolFiltersProvider from the Aster V3 exchangeInfo endpoint."""

    _ASTER_EXCHANGE = Exchange("aster")

    def __init__(
        self,
        provider: SymbolFiltersProvider,
        refresh_interval: timedelta = _DEFAULT_REFRESH_INTERVAL,
        gates: CrossVenueGates | None = None,
        stability: MarketListStabilityRegistry | None = None,
    ) -> None:
        self._provider = provider
        self._refresh_interval = refresh_interval
        self._last_api: AsterV3Api | None = None
        self._last_load: datetime | None = None
        self._gates = gates if gates is not None else CrossVenueGates()
        self._stability = stability

    async def load(self, api: AsterV3Api) -> int:
        """Call exchange_info and register filters. Returns count loaded."""
        try:
            info = await api.exchange_info()
        except Exception as exc:
            logger.warning(
                "aster_exchange_info_failed",
                exc_type=type(exc).__name__,
                error=repr(exc)[:200],
            )
            return 0

        symbols_info = info.get("symbols") or []
        if not isinstance(symbols_info, list):
            logger.warning(
                "aster_exchange_info_malformed",
                reason="symbols is not a list",
            )
            return 0

        # Pick up operator edits to the cross-venue rule files before applying
        # them below, exactly as the ccxt loader does.
        self._gates.refresh()

        dropped = self._provider.unregister_exchange(self._ASTER_EXCHANGE)

        count = 0
        skipped_unknown_step = 0
        not_tradable_count = 0
        for entry in symbols_info:
            if not isinstance(entry, dict):  # pragma: no cover - Aster response shape guard
                continue
            symbol_str = entry.get("symbol")
            if not isinstance(symbol_str, str) or not symbol_str:  # pragma: no cover - missing-symbol guard
                continue

            filters_list = entry.get("filters") or []
            parsed = _parse_aster_filters(filters_list)

            # Tradability from /fapi/v3/exchangeInfo.symbols[].status. Aster
            # mirrors Binance's status enum: TRADING / PENDING_TRADING /
            # SETTLING / CLOSE / BREAK / AUCTION_MATCH.
            status_raw = entry.get("status")
            venue_says = isinstance(status_raw, str) and status_raw.upper() == "TRADING"
            tradable = self._gates.tradable(symbol_str, venue_says=venue_says)
            if not tradable:
                not_tradable_count += 1

            parsed_with_status = SymbolFilters(
                min_qty=parsed.min_qty,
                step_size=parsed.step_size,
                max_qty=parsed.max_qty,
                min_notional=parsed.min_notional,
                price_tick=parsed.price_tick,
                tradable=tradable,
            )

            # Don't register entries with no precision constraint.
            #
            # Why: when Aster reports stepSize=0 (or omits LOT_SIZE entirely -
            # common for newly-listed pairs whose trading rules aren't
            # finalised yet), `floor_quantity` becomes a passthrough and a raw
            # fractional `position_usd / price` gets sent to the exchange.
            if parsed_with_status.step_size <= 0:
                skipped_unknown_step += 1
                logger.warning(
                    "symbol_filters_skipped_unknown_step",
                    exchange=self._ASTER_EXCHANGE.name,
                    symbol=symbol_str,
                    reason="step_size=0 -- symbol will not be tradable until rules are finalised",
                )
                continue

            self._provider.register(
                self._ASTER_EXCHANGE,
                Symbol(symbol_str),
                parsed_with_status,
            )
            count += 1

        # Track for refresh
        self._last_api = api
        self._last_load = datetime.now(UTC)

        if self._stability is not None:
            self._stability.report_load(self._ASTER_EXCHANGE.name, previous_count=dropped, new_count=count)
        logger.info(
            "symbol_filters_loaded",
            source="aster_v3",
            exchange=self._ASTER_EXCHANGE.name,
            count=count,
            skipped_unknown_step=skipped_unknown_step,
            not_tradable=not_tradable_count,
            dropped_on_refresh=dropped,
        )
        return count

    async def maybe_refresh(self) -> None:
        """Reload from Aster's exchangeInfo if older than refresh_interval."""
        if self._last_api is None or self._last_load is None:
            return
        age = datetime.now(UTC) - self._last_load
        if age < self._refresh_interval:
            return
        await self.load(self._last_api)


def _parse_aster_filters(filters_list: list[Any]) -> SymbolFilters:
    """Walk Aster's `filters` array and extract the four we care about."""
    lot_min_qty = Decimal(0)
    lot_step = Decimal(0)
    lot_max_qty = Decimal(0)
    market_min_qty = Decimal(0)
    market_step = Decimal(0)
    market_max_qty = Decimal(0)
    min_notional = Decimal(0)
    price_tick = Decimal(0)

    for f in filters_list:
        if not isinstance(f, dict):  # pragma: no cover - Aster filters-list shape guard
            continue
        ftype = f.get("filterType")
        if ftype == "LOT_SIZE":
            lot_min_qty = _to_decimal(f.get("minQty"))
            lot_step = _to_decimal(f.get("stepSize"))
            lot_max_qty = _to_decimal(f.get("maxQty"))
        elif ftype == "MARKET_LOT_SIZE":
            market_min_qty = _to_decimal(f.get("minQty"))
            market_step = _to_decimal(f.get("stepSize"))
            market_max_qty = _to_decimal(f.get("maxQty"))
        elif ftype == "MIN_NOTIONAL":
            # Aster uses 'notional' per docs; older pairs sometimes report
            # 'minNotional' instead. Accept either.
            min_notional = _to_decimal(f.get("notional") or f.get("minNotional"))
        elif ftype == "PRICE_FILTER":
            price_tick = _to_decimal(f.get("tickSize"))

    return SymbolFilters(
        min_qty=_max_nonzero(lot_min_qty, market_min_qty),
        step_size=_max_nonzero(lot_step, market_step),
        max_qty=_min_nonzero(lot_max_qty, market_max_qty),
        min_notional=min_notional,
        price_tick=price_tick,
    )


def _max_nonzero(a: Decimal, b: Decimal) -> Decimal:
    """max(a, b) treating zero as 'unspecified, defer to the other side'."""
    if a <= 0:
        return b
    if b <= 0:
        return a
    return max(a, b)


def _min_nonzero(a: Decimal, b: Decimal) -> Decimal:
    """min(a, b) treating zero as 'unspecified, defer to the other side'."""
    if a <= 0:
        return b
    if b <= 0:
        return a
    return min(a, b)
