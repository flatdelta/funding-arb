"""Tests for ParquetLiquidityChecker - blocking mode, auto-refresh, notional_usd."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from bot.domain.value_objects.percentages import Ratio
from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair, Symbol
from bot.infrastructure.liquidity.parquet_liquidity_checker import (
    LiquidityThresholds,
    ParquetLiquidityChecker,
)
from data_daemon.domain.models import LiquidityRecord
from data_daemon.infrastructure.persistence.parquet_writer import (
    ParquetMarketDataWriter,
)
from shared.market_data_schema import LIQUIDITY_DIRNAME


_SYM = Symbol("ETHUSDT")
_PAIR = ExchangePair(
    long_exchange=Exchange("aster"),
    short_exchange=Exchange("okx"),
    dex_side=ExchangeKind.DEX,
)
_USD_600 = Decimal("600")
_USD_10K = Decimal("10000")
_USD_100K = Decimal("100000")


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _record(
    symbol: str = "ETHUSDT",
    exchange: str = "aster",
    oi: float = 1_000_000,
    spread: float = 0.01,
    depth: float = 50_000,
    bid: float = 2300.0,
    ask: float = 2300.23,
    *,
    timestamp: datetime | None = None,
    depth_basis: str = "book",
) -> LiquidityRecord:
    # depth_basis defaults to "book" because a row carrying a depth NUMBER
    # always carries the basis that produced it - the collector writes them
    # together.
    return LiquidityRecord(
        timestamp=timestamp or _now(),
        symbol=symbol,
        exchange=exchange,
        oi_usd=oi,
        bid_ask_pct=spread,
        depth_usd=depth,
        best_bid=bid,
        best_ask=ask,
        depth_basis=depth_basis,  # type: ignore[arg-type]
    )


def _write_parquet(root: Path, records: list[LiquidityRecord]) -> Path:
    writer = ParquetMarketDataWriter(str(root))
    writer.initialize()
    writer.append_liquidity(records)
    return root / LIQUIDITY_DIRNAME


def _good_records() -> list[LiquidityRecord]:
    return [
        _record("ETHUSDT", "aster", oi=5_000_000, spread=0.005, depth=100_000),
        _record("ETHUSDT", "okx", oi=200_000_000, spread=0.001, depth=500_000),
    ]


# Blocking vs shadow


class TestBlockingMode:
    @pytest.mark.asyncio
    async def test_blocking_true_rejects(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=100),
                _record("ETHUSDT", "okx", oi=200_000_000),
            ],
        )
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(min_oi_multiple=100), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_shadow_mode_always_passes(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=100),
                _record("ETHUSDT", "okx", oi=200_000_000),
            ],
        )
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(min_oi_multiple=100), blocking=False)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    @pytest.mark.asyncio
    async def test_good_pair_passes_in_blocking(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(tmp_path, _good_records())
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()


# Threshold checks


class TestThresholds:
    @pytest.mark.asyncio
    async def test_low_oi(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=10_000),
                _record("ETHUSDT", "okx", oi=200_000_000),
            ],
        )
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(min_oi_multiple=100), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_low_depth(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, depth=100),
                _record("ETHUSDT", "okx", oi=200_000_000, depth=500_000),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(min_oi_multiple=10, min_depth_ratio=2),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_wide_spread(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=0.8),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.001),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(max_bid_ask_pct=0.3),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()


# Per-leg spread overrides
# Production data analysis showed that long_spread (DEX leg) and short_spread
# (CEX leg) have very different predictive power.


class TestPerLegSpread:
    """Per-leg overrides: max_long_spread_pct / max_short_spread_pct."""

    @pytest.mark.asyncio
    async def test_long_override_blocks_only_long(self, tmp_path: Path) -> None:
        # long_spread = 0.5%, short_spread = 0.05% max_long = 0.3 -> long-side
        # blocks
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=0.5),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.05),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(max_long_spread_pct=0.3, max_short_spread_pct=1.0),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_short_override_blocks_only_short(self, tmp_path: Path) -> None:
        # long_spread = 0.05% (passes), short_spread = 0.6% (fails @ 0.5)
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=0.05),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.6),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(max_long_spread_pct=1.0, max_short_spread_pct=0.5),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_long_zero_disables_long_check(self, tmp_path: Path) -> None:
        # Long spread is huge (5%), but max_long=0 disables the calibration
        # check on it.
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=5.0),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.05),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(
                max_long_spread_pct=0.0,
                max_short_spread_pct=0.5,
                long_spread_hard_cap=0.0,
                short_spread_hard_cap=0.0,
            ),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    @pytest.mark.asyncio
    async def test_short_zero_disables_short_check(self, tmp_path: Path) -> None:
        # Short spread is huge (5%), but max_short=0 disables the calibration
        # check.
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=0.05),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=5.0),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(
                max_long_spread_pct=0.5,
                max_short_spread_pct=0.0,
                long_spread_hard_cap=0.0,
                short_spread_hard_cap=0.0,
            ),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    @pytest.mark.asyncio
    async def test_none_override_falls_back_to_legacy(self, tmp_path: Path) -> None:
        # Both overrides None -> max_bid_ask_pct=0.3 applies to both legs.
        # short_spread=0.4 must trigger via the legacy path.
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=0.05),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.4),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(max_bid_ask_pct=0.3),  # both overrides default to None
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_short_only_active_long_disabled_blocks_on_short(self, tmp_path: Path) -> None:
        """Production target config: only short_spread active."""
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=0.8),  # long is wide
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.6),  # short > 0.5
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(
                max_long_spread_pct=0.0,
                max_short_spread_pct=0.5,
                long_spread_hard_cap=0.0,
                short_spread_hard_cap=0.0,
            ),
            blocking=True,
        )
        # blocked by short, not long
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_short_only_active_long_disabled_passes_when_short_ok(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=1.0),  # long wide but under hard cap
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.4),  # short under 0.5
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(max_long_spread_pct=0.0, max_short_spread_pct=0.5),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    def test_long_spread_limit_property(self) -> None:
        # None -> fallback to max_bid_ask_pct
        th = LiquidityThresholds(max_bid_ask_pct=0.3)
        assert th.long_spread_limit == 0.3
        assert th.short_spread_limit == 0.3

        # Explicit override wins
        th2 = LiquidityThresholds(max_bid_ask_pct=0.3, max_long_spread_pct=0.0, max_short_spread_pct=0.5)
        assert th2.long_spread_limit == 0.0
        assert th2.short_spread_limit == 0.5

        # Mixed: long None (legacy), short overridden
        th3 = LiquidityThresholds(max_bid_ask_pct=0.2, max_short_spread_pct=0.5)
        assert th3.long_spread_limit == 0.2
        assert th3.short_spread_limit == 0.5


# Spread hard caps


class TestSpreadHardCap:
    """Hard caps fire unconditionally regardless of per-leg/legacy settings."""

    @pytest.mark.asyncio
    async def test_long_hard_cap_blocks_even_when_calibration_disabled(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=2.2),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.05),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(
                max_long_spread_pct=0.0,
                max_short_spread_pct=0.5,
                long_spread_hard_cap=1.5,
            ),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_short_hard_cap_blocks_even_when_calibration_disabled(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=0.05),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.7),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(
                max_long_spread_pct=0.5,
                max_short_spread_pct=0.0,
                short_spread_hard_cap=0.5,
            ),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_long_under_hard_cap_passes(self, tmp_path: Path) -> None:
        # 1.4 < 1.5 hard cap -> calibration disable still allows pass
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=1.4),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.05),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(
                max_long_spread_pct=0.0,
                max_short_spread_pct=0.5,
                long_spread_hard_cap=1.5,
            ),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    @pytest.mark.asyncio
    async def test_zero_hard_cap_means_disabled(self, tmp_path: Path) -> None:
        # long_spread_hard_cap=0.0 must not block (consistency with max_*_spread_pct=0 semantics)
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=10.0),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.05),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(
                max_long_spread_pct=0.0,
                max_short_spread_pct=0.5,
                long_spread_hard_cap=0.0,
                short_spread_hard_cap=0.0,
            ),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    @pytest.mark.asyncio
    async def test_hard_cap_fires_before_calibration(self, tmp_path: Path) -> None:
        # When both would block, the hard cap should fire first (it sits in Check
        # 3a, before Check 3b).
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, spread=2.2),
                _record("ETHUSDT", "okx", oi=200_000_000, spread=0.05),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(
                max_long_spread_pct=0.4,  # would also fail (2.2 > 0.4)
                max_short_spread_pct=0.5,
                long_spread_hard_cap=1.5,  # but hard cap fires first
            ),
            blocking=True,
        )
        # Net result: blocked.
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    def test_default_hard_caps_match_prod_targets(self) -> None:
        # Pin the production-targeted defaults so a casual edit to the
        # dataclass doesn't silently relax them.
        th = LiquidityThresholds()
        assert th.long_spread_hard_cap == 1.5
        assert th.short_spread_hard_cap == 0.5


# Position size scaling


class TestScaling:
    @pytest.mark.asyncio
    async def test_600_passes_100k_oi(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=100_000, depth=5_000),
                _record("ETHUSDT", "okx", oi=100_000, depth=5_000),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(min_oi_multiple=100, min_depth_ratio=2),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    @pytest.mark.asyncio
    async def test_10k_blocked_by_100k_oi(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=100_000, depth=50_000),
                _record("ETHUSDT", "okx", oi=100_000, depth=50_000),
            ],
        )
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(min_oi_multiple=100), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_10K) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_100k_passes_on_eth(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=192_000_000, depth=1_600_000),
                _record("ETHUSDT", "okx", oi=1_400_000_000, depth=27_000_000),
            ],
        )
        checker = ParquetLiquidityChecker(
            liquidity_path,
            LiquidityThresholds(min_oi_multiple=100, min_depth_ratio=2),
            blocking=True,
        )
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_100K) == Ratio.one()


# Graceful degradation


class TestGraceful:
    @pytest.mark.asyncio
    async def test_a_symbol_absent_from_a_loaded_dataset_is_refused(self, tmp_path: Path) -> None:
        # Only BTC is covered, so ETH was never measured.
        liquidity_path = _write_parquet(tmp_path, [_record("BTCUSDT", "aster")])
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_one_covered_leg_does_not_vouch_for_the_other(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [_record("ETHUSDT", "aster", oi=500_000_000, depth=5_000_000)],
        )
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_the_refusal_names_the_venue_that_was_not_checked(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [_record("ETHUSDT", "aster", oi=500_000_000, depth=5_000_000)],
        )
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(), blocking=True)
        checker._auto_refresh()

        result = checker._check(symbol="ETHUSDT", long_exchange="aster", short_exchange="okx", position_usd=600.0)

        assert result.passed is False
        assert result.reason == "no_liquidity_data:okx"

    @pytest.mark.asyncio
    async def test_an_absent_dataset_still_lets_trading_through(self, tmp_path: Path) -> None:
        # A dead collector or a stale mount is an infrastructure fault, not a
        # liquidity verdict - halting every entry on it is not this gate's job.
        checker = ParquetLiquidityChecker(tmp_path / "nothing-here", LiquidityThresholds(), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    @pytest.mark.asyncio
    async def test_depth_nobody_measured_is_skipped(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, depth=0, depth_basis=""),
                _record("ETHUSDT", "okx", oi=200_000_000, depth=0, depth_basis=""),
            ],
        )
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(min_depth_ratio=2), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    @pytest.mark.asyncio
    async def test_a_measured_empty_book_is_refused_on_depth(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=5_000_000, depth=0, depth_basis="book"),
                _record("ETHUSDT", "okx", oi=200_000_000, depth=500_000),
            ],
        )
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(min_depth_ratio=2), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

    @pytest.mark.asyncio
    async def test_missing_dataset(self, tmp_path: Path) -> None:
        checker = ParquetLiquidityChecker(tmp_path / "nope", LiquidityThresholds(), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    @pytest.mark.asyncio
    async def test_oi_zero_skipped(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=0, spread=0.005, depth=100_000),
                _record("ETHUSDT", "okx", oi=200_000_000),
            ],
        )
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(min_oi_multiple=100), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()


# Auto-refresh


class TestAutoRefresh:
    @pytest.mark.asyncio
    async def test_picks_up_new_data(self, tmp_path: Path) -> None:
        """Bad data first -> blocks."""
        first_ts = _now() - timedelta(minutes=5)
        liquidity_path = _write_parquet(
            tmp_path,
            [
                _record("ETHUSDT", "aster", oi=100, timestamp=first_ts),
                _record("ETHUSDT", "okx", oi=200_000_000, timestamp=first_ts),
            ],
        )
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds(min_oi_multiple=100), blocking=True)
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()

        # New fragment with later-timestamp good data - fragment-set changes,
        # cache invalidates, latest-row-wins picks up the good row.
        writer = ParquetMarketDataWriter(str(tmp_path))
        writer.initialize()
        writer.append_liquidity(_good_records())
        assert await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()

    def test_no_refresh_when_files_unchanged(self, tmp_path: Path) -> None:
        liquidity_path = _write_parquet(tmp_path, _good_records())
        checker = ParquetLiquidityChecker(liquidity_path, LiquidityThresholds())
        checker._auto_refresh()
        first_seen = checker._seen_files
        checker._auto_refresh()
        assert checker._seen_files == first_seen


class TestUnmeasuredFields:
    """A field the venue never reported arrives as 0.0, and 0.0 satisfies every threshold below it."""

    @staticmethod
    def _checker(tmp_path: Path, records: list[LiquidityRecord], **kw: object) -> ParquetLiquidityChecker:
        checker = ParquetLiquidityChecker(
            _write_parquet(tmp_path, records),
            LiquidityThresholds(min_oi_multiple=10, min_depth_ratio=2, **kw),  # type: ignore[arg-type]
            blocking=True,
        )
        checker._auto_refresh()
        return checker

    def _check(self, checker: ParquetLiquidityChecker) -> object:
        return checker._check(symbol="ETHUSDT", long_exchange="aster", short_exchange="okx", position_usd=600.0)

    def test_a_fully_measured_pair_says_only_ok(self, tmp_path: Path) -> None:
        result = self._check(self._checker(tmp_path, _good_records()))

        assert result.passed
        assert result.reason == "ok"
        assert result.unmeasured == ()

    def test_a_pass_names_what_it_did_not_look_at(self, tmp_path: Path) -> None:
        """extended's ARC leg had no depth at all; the gate passed it and said nothing."""
        result = self._check(
            self._checker(
                tmp_path,
                [
                    _record("ETHUSDT", "aster", oi=5_000_000, spread=0.005, depth=0, depth_basis=""),
                    _record("ETHUSDT", "okx", oi=0, spread=0.001, depth=500_000),
                ],
            )
        )

        assert result.passed
        assert result.reason == "ok:unmeasured=short_oi,long_depth"
        assert result.unmeasured == ("short_oi", "long_depth")

    def test_refusing_unmeasured_is_one_knob(self, tmp_path: Path) -> None:
        """Off by default."""
        records = [
            _record("ETHUSDT", "aster", oi=5_000_000, spread=0.005, depth=0, depth_basis=""),
            _record("ETHUSDT", "okx", oi=200_000_000, spread=0.001, depth=500_000),
        ]

        assert self._check(self._checker(tmp_path / "off", records)).passed
        strict = self._check(self._checker(tmp_path / "on", records, refuse_unmeasured=True))
        assert not strict.passed
        assert strict.reason == "unmeasured:long_depth"

    def test_a_disabled_threshold_is_not_an_unmeasured_field(self, tmp_path: Path) -> None:
        """A threshold of 0 means the operator turned the check off, which is a decision; a missing
        number is not.
        """
        checker = ParquetLiquidityChecker(
            _write_parquet(
                tmp_path,
                [
                    _record("ETHUSDT", "aster", oi=0, spread=0.005, depth=0),
                    _record("ETHUSDT", "okx", oi=0, spread=0.001, depth=0),
                ],
            ),
            LiquidityThresholds(min_oi_multiple=0, min_depth_ratio=0),
            blocking=True,
        )
        checker._auto_refresh()

        result = self._check(checker)

        assert result.passed
        assert result.reason == "ok"

    @pytest.mark.parametrize("leg", ["long", "short"])
    def test_a_zero_spread_counts_as_unmeasured(self, tmp_path: Path, leg: str) -> None:
        """1544 of extended's 3022 rows quoted a spread of exactly zero, because the venue echoes its
        mark into both sides of a thin book.
        """
        spreads = {"long": (0.0, 0.001), "short": (0.005, 0.0)}[leg]
        result = self._check(
            self._checker(
                tmp_path / leg,
                [
                    _record("ETHUSDT", "aster", oi=5_000_000, spread=spreads[0], depth=100_000),
                    _record("ETHUSDT", "okx", oi=200_000_000, spread=spreads[1], depth=500_000),
                ],
            )
        )

        assert result.unmeasured == (f"{leg}_spread",)


class TestRefuseUnmeasuredIsConfigured:
    """The knob has to reach the checker from the config file, because it is flipped per environment:
    dry_run first, live only once its cost there is known.
    """

    def test_the_default_is_off(self) -> None:
        assert LiquidityThresholds().refuse_unmeasured is False

    @pytest.mark.asyncio
    async def test_a_configured_flag_changes_the_verdict(self, tmp_path: Path) -> None:
        records = [
            _record("ETHUSDT", "aster", oi=5_000_000, spread=0.005, depth=0, depth_basis=""),
            _record("ETHUSDT", "okx", oi=200_000_000, spread=0.001, depth=500_000),
        ]

        permissive = ParquetLiquidityChecker(
            _write_parquet(tmp_path / "off", records),
            LiquidityThresholds(min_oi_multiple=10, min_depth_ratio=2),
            blocking=True,
        )
        strict = ParquetLiquidityChecker(
            _write_parquet(tmp_path / "on", records),
            LiquidityThresholds(min_oi_multiple=10, min_depth_ratio=2, refuse_unmeasured=True),
            blocking=True,
        )

        assert await permissive.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.one()
        assert await strict.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600) == Ratio.zero()


# Leg book


class TestLegBook:
    @pytest.mark.asyncio
    async def test_returns_the_snapshot_score_gated_on(self, tmp_path: Path) -> None:
        checker = ParquetLiquidityChecker(_write_parquet(tmp_path, _good_records()), LiquidityThresholds())
        await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600)

        book = checker.leg_book(symbol=_SYM, exchange=Exchange("aster"))
        assert book is not None
        assert book.bid_ask_pct == Decimal("0.005")
        assert book.depth_usd == Decimal(100_000)

    @pytest.mark.asyncio
    async def test_unknown_leg_has_no_book(self, tmp_path: Path) -> None:
        checker = ParquetLiquidityChecker(_write_parquet(tmp_path, _good_records()), LiquidityThresholds())
        await checker.score(symbol=_SYM, pair=_PAIR, notional_usd=_USD_600)

        assert checker.leg_book(symbol=_SYM, exchange=Exchange("bingx")) is None
        assert checker.leg_book(symbol=Symbol("BTCUSDT"), exchange=Exchange("aster")) is None
