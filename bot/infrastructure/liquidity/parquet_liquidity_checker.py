from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl
import structlog

from bot.application.ports.liquidity_checker import LegBook
from bot.domain.value_objects.percentages import Ratio
from bot.domain.value_objects.symbol import Exchange, ExchangePair, Symbol
from shared.market_data_schema import (
    LIQUIDITY_PYARROW_SCHEMA,
    depth_measured,
    partition_files_since,
    scan_dataset,
)


log = structlog.get_logger()

# Cover up to N hours of fragments for the latest-row-wins read.
_LOOKBACK_HOURS = 48


@dataclass(frozen=True, slots=True)
class LiquiditySnapshot:
    """Latest liquidity data for one (symbol, exchange)."""

    symbol: str
    exchange: str
    oi_usd: float
    bid_ask_pct: float
    depth_usd: float
    best_bid: float
    best_ask: float
    depth_basis: str = ""


@dataclass(frozen=True, slots=True)
class LiquidityCheckResult:
    """Detailed result for logging / debugging."""

    passed: bool
    reason: str
    long_exchange: str
    short_exchange: str
    position_usd: float
    long_oi: float
    short_oi: float
    long_depth: float
    short_depth: float
    long_spread_pct: float
    short_spread_pct: float
    # Checks that had a live threshold but no number to apply it to. A pass
    # with a non-empty tuple here is a pass the gate did not earn.
    unmeasured: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LiquidityThresholds:
    min_oi_multiple: float = 100.0
    min_depth_ratio: float = 2.0
    max_bid_ask_pct: float = 0.3
    max_long_spread_pct: float | None = None
    max_short_spread_pct: float | None = None
    long_spread_hard_cap: float = 1.5
    short_spread_hard_cap: float = 0.5
    # When a venue reports no number for a field this gate is configured to
    # police, refuse instead of passing. Off by default: depth is measured on
    # 22-44% of symbols, so flipping this without the coverage work behind it
    # would refuse most pairs.
    refuse_unmeasured: bool = False

    @property
    def long_spread_limit(self) -> float:
        return self.max_bid_ask_pct if self.max_long_spread_pct is None else self.max_long_spread_pct

    @property
    def short_spread_limit(self) -> float:
        return self.max_bid_ask_pct if self.max_short_spread_pct is None else self.max_short_spread_pct


class ParquetLiquidityChecker:
    """Implements bot.application.ports.LiquidityChecker over parquet."""

    def __init__(
        self,
        liquidity_path: str | Path,
        thresholds: LiquidityThresholds,
        *,
        blocking: bool = False,
    ) -> None:
        self._root = Path(liquidity_path)
        self._thresholds = thresholds
        self._blocking = blocking
        self._cache: dict[tuple[str, str], LiquiditySnapshot] = {}
        self._seen_files: frozenset[Path] = frozenset()

    # Port method

    async def score(
        self,
        *,
        symbol: Symbol,
        pair: ExchangePair,
        notional_usd: Decimal,
    ) -> Ratio:
        self._auto_refresh()

        result = self._check(
            symbol=symbol.value,
            long_exchange=pair.long_exchange.name,
            short_exchange=pair.short_exchange.name,
            position_usd=float(notional_usd),
        )

        log.info(
            "liquidity_check",
            symbol=symbol.value,
            passed=result.passed,
            blocking=self._blocking,
            reason=result.reason,
            long_exch=result.long_exchange,
            short_exch=result.short_exchange,
            position_usd=f"${result.position_usd:,.0f}",
            long_oi=f"${result.long_oi:,.0f}",
            short_oi=f"${result.short_oi:,.0f}",
            long_depth=f"${result.long_depth:,.0f}",
            short_depth=f"${result.short_depth:,.0f}",
            long_spread=f"{result.long_spread_pct:.4f}%",
            short_spread=f"{result.short_spread_pct:.4f}%",
            unmeasured=",".join(result.unmeasured),
        )

        if not result.passed and self._blocking:
            return Ratio.zero()
        return Ratio.one()

    def leg_book(self, *, symbol: Symbol, exchange: Exchange) -> LegBook | None:
        """The cached snapshot `score` just gated on - same row, same age."""
        snap = self._cache.get((symbol.value, exchange.name))
        if snap is None:
            return None
        return LegBook(bid_ask_pct=Decimal(str(snap.bid_ask_pct)), depth_usd=Decimal(str(snap.depth_usd)))

    # Refresh

    def _auto_refresh(self) -> None:
        if not self._root.exists():
            return
        cutoff = datetime.now(UTC) - timedelta(hours=_LOOKBACK_HOURS)
        relevant = partition_files_since(self._root, cutoff)
        if relevant == self._seen_files:
            return
        self._refresh(relevant, cutoff)

    def _refresh(self, files: frozenset[Path], cutoff: datetime) -> None:
        self._cache = {}
        self._seen_files = files
        if not files:  # pragma: no cover - empty-file-set early return
            return

        df = scan_dataset(files, LIQUIDITY_PYARROW_SCHEMA).collect().filter(pl.col("timestamp") >= cutoff)
        if df.is_empty():  # pragma: no cover - all-rows-out-of-window guard
            return

        # Latest row per (symbol, exchange).
        df = df.sort("timestamp").group_by(["symbol", "exchange"]).last()

        for row in df.iter_rows(named=True):
            sym = row["symbol"]
            exch = row["exchange"]
            self._cache[(sym, exch)] = LiquiditySnapshot(
                symbol=sym,
                exchange=exch,
                oi_usd=float(row["oi_usd"] or 0.0),
                bid_ask_pct=float(row["bid_ask_pct"] or 0.0),
                depth_usd=float(row["depth_usd"] or 0.0),
                depth_basis=str(row.get("depth_basis") or ""),
                best_bid=float(row["best_bid"] or 0.0),
                best_ask=float(row["best_ask"] or 0.0),
            )

        log.debug(
            "parquet_liquidity_cache_refreshed",
            unique=len(self._cache),
            files=len(files),
        )

    # Core logic (mirrors CsvLiquidityChecker._check)

    def _check(
        self,
        symbol: str,
        long_exchange: str,
        short_exchange: str,
        position_usd: float,
    ) -> LiquidityCheckResult:
        long_snap = self._cache.get((symbol, long_exchange))
        short_snap = self._cache.get((symbol, short_exchange))

        long_oi = long_snap.oi_usd if long_snap else 0.0
        short_oi = short_snap.oi_usd if short_snap else 0.0
        long_depth = long_snap.depth_usd if long_snap else 0.0
        short_depth = short_snap.depth_usd if short_snap else 0.0
        # The meaning of a (depth_usd, depth_basis) pair lives in one place -
        # shared.market_data_schema.depth_measured - imported by this checker,
        # the backtester's mirror and the writer's tests alike, so the two ends
        # of the parquet contract cannot drift apart silently again.
        long_depth_measured = depth_measured(long_depth, long_snap.depth_basis if long_snap else "")
        short_depth_measured = depth_measured(short_depth, short_snap.depth_basis if short_snap else "")
        long_spread = long_snap.bid_ask_pct if long_snap else 0.0
        short_spread = short_snap.bid_ask_pct if short_snap else 0.0

        def _result(*, passed: bool, reason: str, unmeasured: tuple[str, ...] = ()) -> LiquidityCheckResult:
            return LiquidityCheckResult(
                passed=passed,
                reason=reason,
                long_exchange=long_exchange,
                short_exchange=short_exchange,
                position_usd=position_usd,
                long_oi=long_oi,
                short_oi=short_oi,
                long_depth=long_depth,
                short_depth=short_depth,
                long_spread_pct=long_spread,
                short_spread_pct=short_spread,
                unmeasured=unmeasured,
            )

        if not self._cache:
            # The dataset itself is missing - a stale mount, a dead collector,
            # a bad path. Failing closed here would halt all entries on an
            # infrastructure fault, which is not this gate's job, so pass and
            # let the reason say why.
            return _result(passed=True, reason="dataset_unavailable")

        missing = [venue for venue, snap in ((long_exchange, long_snap), (short_exchange, short_snap)) if snap is None]
        if missing:
            # A leg we have no snapshot for is a leg we did not check, and that
            # is not the same as a leg that passed.
            return _result(passed=False, reason="no_liquidity_data:" + ",".join(missing))

        if position_usd <= 0:  # pragma: no cover - zero/negative position-usd guard
            return _result(passed=True, reason="no_position_size")

        th = self._thresholds
        min_oi = position_usd * th.min_oi_multiple

        # A field the venue never reported reads as 0.0, and 0.0 walks through
        # every comparison below untouched. That is not a pass: it is the check
        # switching itself off, which is how a leg with no measured depth at
        # all scored as well as a deep one.
        unmeasured: list[str] = []
        if th.min_oi_multiple > 0:
            unmeasured += [f"{leg}_oi" for leg, oi in (("long", long_oi), ("short", short_oi)) if oi <= 0]
        if th.min_depth_ratio > 0:
            # Ask the BASIS, not the value.
            unmeasured += [
                f"{leg}_depth"
                for leg, measured in (("long", long_depth_measured), ("short", short_depth_measured))
                if not measured
            ]
        if (th.long_spread_limit > 0 or th.long_spread_hard_cap > 0) and long_spread <= 0:
            unmeasured.append("long_spread")
        if (th.short_spread_limit > 0 or th.short_spread_hard_cap > 0) and short_spread <= 0:
            unmeasured.append("short_spread")

        if unmeasured and th.refuse_unmeasured:
            return _result(
                passed=False,
                reason="unmeasured:" + ",".join(unmeasured),
                unmeasured=tuple(unmeasured),
            )

        if long_oi > 0 and long_oi < min_oi:  # pragma: no cover - long-OI rejection (live edge)
            return _result(
                passed=False,
                reason=f"long_oi:{long_oi / position_usd:.0f}x<{th.min_oi_multiple:.0f}x",
                unmeasured=tuple(unmeasured),
            )
        if short_oi > 0 and short_oi < min_oi:  # pragma: no cover - short-OI rejection (live edge)
            return _result(
                passed=False,
                reason=f"short_oi:{short_oi / position_usd:.0f}x<{th.min_oi_multiple:.0f}x",
                unmeasured=tuple(unmeasured),
            )

        if th.min_depth_ratio > 0:
            if (
                long_depth_measured and long_depth / position_usd < th.min_depth_ratio
            ):  # pragma: no cover - long-depth rejection
                return _result(
                    passed=False,
                    reason=f"long_depth:{long_depth / position_usd:.2f}x<{th.min_depth_ratio}x",
                    unmeasured=tuple(unmeasured),
                )
            if (
                short_depth_measured and short_depth / position_usd < th.min_depth_ratio
            ):  # pragma: no cover - short-depth rejection
                return _result(
                    passed=False,
                    reason=f"short_depth:{short_depth / position_usd:.2f}x<{th.min_depth_ratio}x",
                    unmeasured=tuple(unmeasured),
                )

        if th.long_spread_hard_cap > 0 and long_spread > th.long_spread_hard_cap:
            return _result(
                passed=False,
                reason=f"long_spread_hard:{long_spread:.4f}%>{th.long_spread_hard_cap}%",
                unmeasured=tuple(unmeasured),
            )
        if th.short_spread_hard_cap > 0 and short_spread > th.short_spread_hard_cap:
            return _result(
                passed=False,
                reason=f"short_spread_hard:{short_spread:.4f}%>{th.short_spread_hard_cap}%",
                unmeasured=tuple(unmeasured),
            )

        long_limit = th.long_spread_limit
        short_limit = th.short_spread_limit
        if long_limit > 0 and long_spread > long_limit:
            return _result(
                passed=False,
                reason=f"long_spread:{long_spread:.4f}%>{long_limit}%",
                unmeasured=tuple(unmeasured),
            )
        if short_limit > 0 and short_spread > short_limit:  # pragma: no cover - short-spread soft-cap rejection
            return _result(
                passed=False,
                reason=f"short_spread:{short_spread:.4f}%>{short_limit}%",
                unmeasured=tuple(unmeasured),
            )

        if unmeasured:
            return _result(
                passed=True,
                reason="ok:unmeasured=" + ",".join(unmeasured),
                unmeasured=tuple(unmeasured),
            )
        return _result(passed=True, reason="ok")
