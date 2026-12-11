"""Command: collect liquidity from all exchanges + enrich watchlist symbols."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import structlog

from data_daemon.application.error_counters import ErrorCounters, categorize_exception
from data_daemon.application.rate_budget import RateBudgetBoard
from data_daemon.domain.entities.watchlist import Watchlist
from data_daemon.domain.models import LiquidityRecord
from data_daemon.domain.ports import (
    FundingRateReader,
    LiquiditySource,
    MarketDataWriter,
    WatchlistStore,
)
from shared.venues import VENUES


log = structlog.get_logger()

# DEX classification for auto-seeding the watchlist by DEX-CEX funding spread.
_DAEMON_ONLY_DEX: frozenset[str] = frozenset({"paradex"})
_DEX_NAMES: frozenset[str] = frozenset(name for name, d in VENUES.items() if d.is_dex) | _DAEMON_ONLY_DEX


class CollectLiquidityHandler:
    def __init__(
        self,
        sources: list[LiquiditySource],
        writer: MarketDataWriter,
        watchlist_store: WatchlistStore,
        watchlist_ttl_hours: int = 48,
        depth_range_pct: float = 1.0,
        max_enrichment_pairs: int = 50,
        funding_reader: FundingRateReader | None = None,
        funding_lookback_hours: int = 6,
        counters: ErrorCounters | None = None,
        rate_budget: RateBudgetBoard | None = None,
    ) -> None:
        self._sources = sources
        self._writer = writer
        self._rate_budget = rate_budget
        self._watchlist_store = watchlist_store
        self._ttl_hours = watchlist_ttl_hours
        self._depth_range_pct = depth_range_pct
        self._max_enrichment_pairs = max_enrichment_pairs
        self._counters = counters
        # Optional: when supplied, _auto_seed_watchlist ranks by abs(funding
        # spread) between DEX and CEX rather than by CEX OI. The strategy
        # trades funding-extreme exotics whose OI is irrelevant - using OI was
        # seeding the watchlist with majors (BTC/ETH/SOL) that the bot never
        # actually trades.
        self._funding_reader = funding_reader
        self._funding_lookback_hours = funding_lookback_hours
        self._watchlist: Watchlist | None = None

    # public

    async def execute(self) -> int:
        """Collect bulk liquidity + enrich watchlist; return total written."""
        if self._watchlist is None:
            self._watchlist = self._watchlist_store.load(self._ttl_hours)
            log.info(
                "watchlist_loaded",
                symbols=len(self._watchlist.symbols),
                pairs=self._watchlist.total_pairs,
            )

        now = datetime.now(UTC)

        # Bulk liquidity
        bulk = await self._fetch_bulk(now)

        # Auto-seed watchlist from bulk data (DEX & CEX symbols)
        seeded = self._auto_seed_watchlist(bulk)
        if seeded:
            log.info("watchlist_auto_seeded", new_pairs=seeded)
            self._watchlist_store.save(self._watchlist)

        # Expire stale watchlist entries (domain logic on the entity)
        expired = self._watchlist.expire()
        if expired:
            log.info(
                "watchlist_expired",
                expired_pairs=expired,
                remaining=self._watchlist.total_pairs,
            )

        # Enrich watchlist symbols with real orderbook
        enriched = await self._enrich_watchlist(now)
        enriched = self._carry_open_interest(bulk, enriched)

        # Exclude bulk records that were enriched
        enriched_pairs = self._watchlist.enriched_exchanges()
        if enriched_pairs:
            before = len(bulk)
            bulk = [r for r in bulk if (r.symbol, r.exchange) not in enriched_pairs]
            skipped = before - len(bulk)
            if skipped:
                log.debug("bulk_liquidity_deduped", skipped=skipped)

        all_records = bulk + enriched
        if all_records:
            written = self._writer.append_liquidity(all_records)
            log.info(
                "liquidity_collected",
                bulk=len(bulk),
                enriched=len(enriched),
                total=written,
            )
            return written
        return 0

    def update_watchlist(
        self, symbol: str, dex_name: str, cex_name: str
    ) -> None:  # pragma: no cover - watchlist external entrypoint, lazy-init covered by daemon-tick
        """Called by the bot/scanner when an opportunity is spotted."""
        if self._watchlist is None:
            self._watchlist = self._watchlist_store.load(self._ttl_hours)
        self._watchlist.add_pair(symbol, dex_name, cex_name)
        self._watchlist_store.save(self._watchlist)

    def persist_watchlist(self) -> None:  # pragma: no cover - shutdown hook
        """Save current watchlist state (call on shutdown)."""
        if self._watchlist is not None:
            self._watchlist_store.save(self._watchlist)

    # private

    def _auto_seed_watchlist(self, bulk: list[LiquidityRecord]) -> int:
        """Seed watchlist from bulk data: find symbols on both DEX and CEX."""
        if self._watchlist is None:  # pragma: no cover - guard for unloaded-watchlist
            return 0

        sym_dexes, sym_cexes, sym_oi = self._partition_bulk(bulk)
        self._add_funding_listings(sym_dexes, sym_cexes)
        cross_listed = set(sym_dexes) & set(sym_cexes)
        if not cross_listed:
            return 0

        spreads = self._compute_funding_spreads(cross_listed)
        if spreads:
            ranked = sorted(
                cross_listed,
                key=lambda s: spreads.get(s, 0.0),
                reverse=True,
            )
            log.debug(
                "watchlist_seed_method",
                method="funding_spread",
                cross_listed=len(cross_listed),
                with_spread_data=len(spreads),
            )
        else:
            ranked = sorted(cross_listed, key=lambda s: sym_oi.get(s, 0), reverse=True)
            log.debug(
                "watchlist_seed_method",
                method="cex_oi_fallback",
                cross_listed=len(cross_listed),
            )

        top_symbols = ranked[: self._max_enrichment_pairs]

        added = 0
        for sym in top_symbols:
            for dex in sym_dexes[sym]:
                for cex in sym_cexes[sym]:
                    self._watchlist.add_pair(sym, dex, cex)
                    added += 1

        return added

    @staticmethod
    def _partition_bulk(
        bulk: list[LiquidityRecord],
    ) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, float]]:
        """Group bulk records by exchange type. Returns (sym_dexes, sym_cexes, sym_oi)."""
        sym_dexes: dict[str, set[str]] = defaultdict(set)
        sym_cexes: dict[str, set[str]] = defaultdict(set)
        sym_oi: dict[str, float] = defaultdict(float)
        for rec in bulk:
            if rec.exchange in _DEX_NAMES:
                sym_dexes[rec.symbol].add(rec.exchange)
            else:
                sym_cexes[rec.symbol].add(rec.exchange)
                sym_oi[rec.symbol] = max(sym_oi[rec.symbol], rec.oi_usd)
        return sym_dexes, sym_cexes, sym_oi

    @staticmethod
    def _carry_open_interest(
        bulk: list[LiquidityRecord],
        enriched: list[LiquidityRecord],
    ) -> list[LiquidityRecord]:
        """Keep the bulk row's open interest when the book row replaces it."""
        if not enriched or not bulk:
            return enriched
        oi_by_key = {(r.symbol, r.exchange): r.oi_usd for r in bulk if r.oi_usd > 0}
        if not oi_by_key:
            return enriched
        carried = 0
        out: list[LiquidityRecord] = []
        for record in enriched:
            if record.oi_usd <= 0:
                oi = oi_by_key.get((record.symbol, record.exchange), 0.0)
                if oi > 0:
                    record = replace(record, oi_usd=oi)
                    carried += 1
            out.append(record)
        if carried:
            log.debug("liquidity_open_interest_carried", records=carried)
        return out

    def _add_funding_listings(
        self,
        sym_dexes: dict[str, set[str]],
        sym_cexes: dict[str, set[str]],
    ) -> None:
        """Learn venue membership from funding as well as from liquidity."""
        if self._funding_reader is None:
            return
        cutoff = datetime.now(UTC) - timedelta(hours=self._funding_lookback_hours)
        seen = 0
        for sample in self._funding_reader.read_recent_samples(None, cutoff):
            seen += 1
            if sample.exchange in _DEX_NAMES:
                sym_dexes[sample.symbol].add(sample.exchange)
            else:
                sym_cexes[sample.symbol].add(sample.exchange)
        log.debug("watchlist_funding_listings", samples=seen)

    def _compute_funding_spreads(self, symbols: set[str]) -> dict[str, float]:
        """Return ``{symbol: max_abs_dex_cex_spread_per_8h}`` from recent funding data."""
        if self._funding_reader is None:
            return {}

        cutoff = datetime.now(UTC) - timedelta(hours=self._funding_lookback_hours)
        per_sym_exch: dict[str, dict[str, float]] = defaultdict(dict)

        for sample in self._funding_reader.read_recent_samples(symbols, cutoff):
            per_sym_exch[sample.symbol][sample.exchange] = sample.rate_8h

        spreads: dict[str, float] = {}
        for sym, by_exch in per_sym_exch.items():
            max_spread = 0.0
            items = list(by_exch.items())
            for i, (ex_a, r_a) in enumerate(items):
                for ex_b, r_b in items[i + 1 :]:
                    a_is_dex = ex_a in _DEX_NAMES
                    b_is_dex = ex_b in _DEX_NAMES
                    if a_is_dex == b_is_dex:
                        continue  # only DEX-CEX pairs
                    spread = abs(r_a - r_b)
                    if spread > max_spread:
                        max_spread = spread
            if max_spread > 0:
                spreads[sym] = max_spread
        return spreads

    async def _fetch_bulk(self, now: datetime) -> list[LiquidityRecord]:
        tasks = [src.fetch_liquidity(now) for src in self._sources]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        records: list[LiquidityRecord] = []
        for src, result in zip(self._sources, results, strict=True):
            if isinstance(result, BaseException):  # pragma: no cover - per-source error path
                category = categorize_exception(result)
                log.error(
                    "liquidity_fetch_failed",
                    exchange=src.exchange_name,
                    error=str(result),
                    category=category.value,
                )
                if self._counters is not None:
                    self._counters.bump(src.exchange_name, category)
                continue
            records.extend(result)
            if self._rate_budget is not None:
                headers = getattr(src, "last_response_headers", None)
                if callable(headers):
                    self._rate_budget.record(src.exchange_name, headers())
        return records

    async def _enrich_watchlist(self, now: datetime) -> list[LiquidityRecord]:
        if self._watchlist is None or self._watchlist.is_empty():
            return []

        source_map: dict[str, LiquiditySource] = {src.exchange_name: src for src in self._sources}
        tasks: list[asyncio.Task[LiquidityRecord | None]] = []
        # Parallel array - task at index i was launched against exchange task_owners[i].
        task_owners: list[str] = []
        seen: set[str] = set()

        for pair in self._watchlist.enrichment_pairs():
            for exch_name in (pair.dex, pair.cex):
                cache_key = f"{pair.symbol}:{exch_name}"
                if cache_key in seen:
                    continue
                seen.add(cache_key)
                source = source_map.get(exch_name)
                if source is None:
                    continue
                if self._rate_budget is not None and self._rate_budget.should_hold(exch_name):
                    # Enrichment is the elastic phase: skipping it costs one
                    # venue one cycle of per-symbol depth; not skipping it when
                    # the budget is at the reserve is a bet that the bot won't
                    # need the remainder to open or close in the same minute.
                    continue
                tasks.append(
                    asyncio.ensure_future(
                        source.fetch_orderbook_depth(
                            symbol=pair.symbol,
                            timestamp=now,
                            depth_range_pct=self._depth_range_pct,
                        )
                    )
                )
                task_owners.append(exch_name)

        if not tasks:
            return []

        results = await asyncio.gather(*tasks, return_exceptions=True)
        if self._counters is not None:  # pragma: no cover - per-source error attribution
            for owner, result in zip(task_owners, results, strict=True):
                if isinstance(result, BaseException):
                    self._counters.bump(owner, categorize_exception(result))
        enriched = [r for r in results if isinstance(r, LiquidityRecord)]
        if enriched:
            log.info(
                "watchlist_enriched",
                records=len(enriched),
                symbols=len(self._watchlist.symbols),
            )
        return enriched
