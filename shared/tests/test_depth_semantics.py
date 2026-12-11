"""The one reading of a (depth_usd, depth_basis) pair."""

from __future__ import annotations

import pytest

from shared.market_data_schema import DepthReading, classify_depth, depth_measured


class TestTheTable:
    @pytest.mark.parametrize(
        ("depth_usd", "depth_basis", "expected"),
        [
            # A positive number is proof of measurement on its own - the
            # dataset predates the basis column by months, and those windows
            # carry real depth with no basis at all.
            (50_000.0, "book", DepthReading.MEASURED),
            (50_000.0, "rest", DepthReading.MEASURED),
            (50_000.0, "", DepthReading.MEASURED),
            (50_000.0, None, DepthReading.MEASURED),
            # A zero with a basis: the book was read and holds nothing. dydx
            # CROUSDT, phemex KASUSDT, 27 apex markets - facts about the
            # market, refused on depth, not gaps in ours.
            (0.0, "book", DepthReading.MEASURED_EMPTY),
            (0.0, "rest", DepthReading.MEASURED_EMPTY),
            (0.0, "", DepthReading.UNMEASURED),
            (0.0, None, DepthReading.UNMEASURED),
        ],
    )
    def test_classify(self, depth_usd: float, depth_basis: str | None, expected: DepthReading) -> None:
        assert classify_depth(depth_usd, depth_basis) is expected

    @pytest.mark.parametrize(
        ("depth_usd", "depth_basis"),
        [(50_000.0, ""), (50_000.0, None), (0.0, "book"), (0.0, "rest")],
    )
    def test_the_predicate_is_everything_but_unmeasured(self, depth_usd: float, depth_basis: str | None) -> None:
        assert depth_measured(depth_usd, depth_basis)
        assert classify_depth(depth_usd, depth_basis) is not DepthReading.UNMEASURED

    def test_the_predicate_denies_only_the_unmeasured(self) -> None:
        assert not depth_measured(0.0, "")
        assert not depth_measured(0.0, None)


class TestTheConsumersImportRatherThanRederive:
    """The structural point of the fix: a grep-level guarantee that the two gates branch on the shared
    predicate, not on a local copy.
    """

    def test_the_bot_checker_uses_the_shared_predicate(self) -> None:
        import inspect

        from bot.infrastructure.liquidity import parquet_liquidity_checker as mod

        assert mod.depth_measured is depth_measured
        assert "depth_measured(" in inspect.getsource(mod.ParquetLiquidityChecker._check)

    def test_the_backtester_gate_uses_the_shared_predicate(self) -> None:
        import inspect

        from backtester.engine import liquidity_gate as mod

        assert mod.depth_measured is depth_measured
        assert "depth_measured(" in inspect.getsource(mod.passes_liquidity)
