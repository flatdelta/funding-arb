"""Phase1 attribution logging - verifies scan_phase1_attribution event emits correct counters for each
rejection reason in ScanOpportunitiesUseCase.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from bot.application.use_cases.scan_opportunities import (
    ScanOpportunitiesUseCase,
    ScanRequest,
)
from bot.domain.services.composite_scorer import CompositeScorer
from bot.domain.services.config import (
    FilterConfig,
    ScoringConfig,
    ScoringWeights,
)
from bot.domain.services.opportunity_filter import OpportunityFilter
from bot.domain.services.rate_persistence import RatePersistenceService
from bot.domain.services.rate_series import RateSeries
from bot.domain.value_objects.money import Quantity
from bot.domain.value_objects.percentages import (
    AnnualRate,
    Ratio,
    SlippagePct,
)
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)
from bot.infrastructure.market_data.null_tradability_checker import NullTradabilityChecker
from bot.infrastructure.volatility.null_volatility_checker import NullVolatilityChecker
from bot.tests.unit.application._fakes.builders import quote, rate_series_constant
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeExchangeGateway,
    FakeFeeProvider,
    FakeLiquidityChecker,
    FakeRateRepository,
)


ANCHOR = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


# Configurable stubs for tradability and volatility


class _StubTradability:
    """Per-(symbol, exchange) tradability stub."""

    def __init__(self, blocked: set[tuple[Symbol, Exchange]] | None = None) -> None:
        self.blocked = blocked or set()

    def is_tradable(self, symbol: Symbol, exchange: Exchange) -> bool:
        return (symbol, exchange) not in self.blocked


class _StubVolatility:
    """Per-symbol volatility blocker."""

    def __init__(self, blocked_symbols: set[Symbol] | None = None) -> None:
        self.blocked = blocked_symbols or set()

    async def check(self, *, symbol: Symbol) -> bool:
        return symbol not in self.blocked


# Fixtures


def _filter_cfg(min_apr_frac: str = "0.5", min_stability: str = "0.6", min_history_h: str = "24"):
    return FilterConfig(
        min_rate_history_hours=Decimal(min_history_h),
        min_avg_spread_3d_apr=AnnualRate.from_fraction(min_apr_frac),
        min_rate_stability_3d=Ratio.from_fraction(min_stability),
        max_entry_spread_pct=SlippagePct.from_percent("-0.5"),
    )


def _scoring_cfg():
    return ScoringConfig(
        weights=ScoringWeights(
            w_persistence=Ratio.from_fraction("0.3"),
            w_breakeven=Ratio.from_fraction("0.3"),
            w_magnitude=Ratio.from_fraction("0.25"),
            w_streak=Ratio.from_fraction("0.1"),
            w_entry_penalty=Ratio.from_fraction("0.1"),
        ),
        breakeven_max_hours=Decimal(48),
        magnitude_scale_apr=AnnualRate.from_percent("500"),
        streak_saturation_hours=Decimal(48),
        max_entry_spread_pct=SlippagePct.from_percent("-0.5"),
    )


def _build(
    *,
    rates: FakeRateRepository,
    gateways: dict,
    tradability: Any | None = None,
    volatility: Any | None = None,
    filter_cfg: FilterConfig | None = None,
    market_stability: Any | None = None,
):
    from bot.infrastructure.market_data.null_symbols_filters import (
        NullSymbolFiltersProvider,
    )

    cfg = filter_cfg or _filter_cfg()
    return ScanOpportunitiesUseCase(
        rates=rates,
        gateways=gateways,
        fees=FakeFeeProvider(),
        liquidity=FakeLiquidityChecker(),
        clock=FakeClock(current=ANCHOR),
        tradability=tradability or NullTradabilityChecker(),
        symbol_filters=NullSymbolFiltersProvider(),
        volatility=volatility or NullVolatilityChecker(),
        rate_service=RatePersistenceService(),
        filter_service=OpportunityFilter(cfg),
        scorer=CompositeScorer(_scoring_cfg()),
        filter_config=cfg,
        market_stability=market_stability,
    )


def _aster_binance_pair() -> ExchangePair:
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _wire_profitable_pair(*, symbol: Symbol, rates: FakeRateRepository, gateways: dict) -> None:
    long_ex = Exchange("aster")
    short_ex = Exchange("binance")
    rates.series[(symbol, long_ex)] = rate_series_constant(
        symbol=symbol,
        exchange=long_ex,
        hourly_rate_str="0.00001",
        anchor=ANCHOR,
    )
    rates.series[(symbol, short_ex)] = rate_series_constant(
        symbol=symbol,
        exchange=short_ex,
        hourly_rate_str="0.0001",
        anchor=ANCHOR,
    )
    gateways[long_ex].quotes[symbol] = quote(
        symbol=symbol,
        exchange=long_ex,
        mid_price="60000",
        anchor=ANCHOR,
    )
    gateways[short_ex].quotes[symbol] = quote(
        symbol=symbol,
        exchange=short_ex,
        mid_price="60000",
        anchor=ANCHOR,
    )


@pytest.fixture
def captured_logs():
    """Capture logger.info() calls on the module-level logger."""
    from unittest.mock import patch

    # The list of events accumulates across calls within one test
    events: list[dict[str, Any]] = []

    def _record(event_name: str, **kwargs: Any) -> None:
        events.append({"event": event_name, **kwargs})

    with patch("bot.application.use_cases.scan_opportunities.logger") as mock_logger:
        # Make .info(name, **kwargs) record into our list
        mock_logger.info.side_effect = _record
        # .warning, .error, .debug also need stubs so any unrelated calls don't
        # blow up the test (they're harmless no-ops then)
        mock_logger.warning.side_effect = _record
        mock_logger.error.side_effect = _record
        mock_logger.debug.side_effect = _record
        yield events


def _attribution_event(captured: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the single scan_phase1_attribution event from captured logs."""
    matches = [e for e in captured if e.get("event") == "scan_phase1_attribution"]
    assert len(matches) == 1, f"expected exactly 1 scan_phase1_attribution event, got {len(matches)}"
    return matches[0]


# Tests


class TestPhase1Attribution:
    """Each kind of drop bumps the right counter."""

    @pytest.mark.asyncio
    async def test_happy_path_passes_no_drops(self, captured_logs):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        uc = _build(rates=rates, gateways=gateways)
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["passed"] == 1
        assert ev["total_combos"] == 1
        # All drop counters zero
        for k in (
            "vol_blocking",
            "gateway_missing_long",
            "gateway_missing_short",
            "tradability_long",
            "tradability_short",
            "no_rate_stats",
            "low_avg_spread",
            "low_stability",
            "low_history",
        ):
            assert ev[k] == 0, f"expected {k}=0, got {ev[k]}"

    @pytest.mark.asyncio
    async def test_volatility_blocks_counts_per_pair(self, captured_logs):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        uc = _build(
            rates=rates,
            gateways=gateways,
            volatility=_StubVolatility(blocked_symbols={btc}),
        )
        # 1 symbol x 2 pairs = 2 combos blocked by vol
        pair2 = ExchangePair(
            long_exchange=Exchange("binance"),
            short_exchange=Exchange("aster"),
            dex_side=ExchangeKind.DEX,
        )
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(), pair2),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["vol_blocking"] == 2
        assert ev["passed"] == 0
        assert ev["total_combos"] == 2

    @pytest.mark.asyncio
    async def test_gateway_missing_counted(self, captured_logs):
        rates = FakeRateRepository()
        # only aster gateway, binance missing
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
        }
        btc = Symbol("BTCUSDT")

        uc = _build(rates=rates, gateways=gateways)
        # short exchange = binance is missing
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["gateway_missing_short"] == 1
        assert ev["gateway_missing_long"] == 0
        assert ev["passed"] == 0

    @pytest.mark.asyncio
    async def test_tradability_long_counted(self, captured_logs):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        uc = _build(
            rates=rates,
            gateways=gateways,
            tradability=_StubTradability(blocked={(btc, Exchange("aster"))}),
        )
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["tradability_long"] == 1
        assert ev["tradability_short"] == 0
        assert ev["passed"] == 0

    @pytest.mark.asyncio
    async def test_tradability_short_counted(self, captured_logs):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        uc = _build(
            rates=rates,
            gateways=gateways,
            tradability=_StubTradability(blocked={(btc, Exchange("binance"))}),
        )
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["tradability_short"] == 1
        assert ev["tradability_long"] == 0
        assert ev["passed"] == 0

    @pytest.mark.asyncio
    async def test_no_rate_stats_counted(self, captured_logs):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        # Wire empty series for both legs - RatePersistence.compute() returns None
        for ex in (Exchange("aster"), Exchange("binance")):
            rates.series[(btc, ex)] = RateSeries(symbol=btc, exchange=ex, samples=())

        uc = _build(rates=rates, gateways=gateways)
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["no_rate_stats"] == 1
        assert ev["passed"] == 0

    @pytest.mark.asyncio
    async def test_low_avg_spread_counted(self, captured_logs):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        # Set min_avg_spread_3d_apr above the actual spread to force a drop.
        cfg = _filter_cfg(min_apr_frac="5.0")
        uc = _build(rates=rates, gateways=gateways, filter_cfg=cfg)
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["low_avg_spread"] == 1
        assert ev["low_stability"] == 0
        assert ev["low_history"] == 0
        assert ev["passed"] == 0

    @pytest.mark.asyncio
    async def test_low_stability_counted(self, captured_logs):
        """Constant positive spread = stability=1.0; require >1.0 to force fail."""
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        # Build series with mostly negative spread (low stability) short < long
        # means spread is negative -> fraction_positive ~ 0
        long_ex = Exchange("aster")
        short_ex = Exchange("binance")
        rates.series[(btc, long_ex)] = rate_series_constant(
            symbol=btc,
            exchange=long_ex,
            hourly_rate_str="0.0005",
            anchor=ANCHOR,
        )
        rates.series[(btc, short_ex)] = rate_series_constant(
            symbol=btc,
            exchange=short_ex,
            hourly_rate_str="0.0001",
            anchor=ANCHOR,
        )
        gateways[long_ex].quotes[btc] = quote(symbol=btc, exchange=long_ex, mid_price="60000", anchor=ANCHOR)
        gateways[short_ex].quotes[btc] = quote(symbol=btc, exchange=short_ex, mid_price="60000", anchor=ANCHOR)

        # avg_apr will be negative (~-3.5), but min_apr is set to a very negative
        # number so it passes; stability=0 fails the 0.6 threshold.
        cfg = _filter_cfg(min_apr_frac="-10", min_stability="0.6")
        uc = _build(rates=rates, gateways=gateways, filter_cfg=cfg)
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["low_stability"] == 1
        assert ev["low_avg_spread"] == 0
        assert ev["passed"] == 0

    @pytest.mark.asyncio
    async def test_attribution_sums_to_total_combos(self, captured_logs):
        """Conservation property: sum(passed + all rejects) == total_combos."""
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        eth = Symbol("ETHUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)
        # ETH: tradability blocked on long 2 symbols x 1 pair = 2 combos: 1
        # passed, 1 tradability_long

        uc = _build(
            rates=rates,
            gateways=gateways,
            tradability=_StubTradability(blocked={(eth, Exchange("aster"))}),
        )
        await uc.execute(
            ScanRequest(
                symbols=(btc, eth),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        all_rejects = sum(
            ev[k]
            for k in (
                "vol_blocking",
                "gateway_missing_long",
                "gateway_missing_short",
                "tradability_long",
                "tradability_short",
                "no_rate_stats",
                "low_avg_spread",
                "low_stability",
                "low_history",
            )
        )
        assert ev["passed"] + all_rejects == ev["total_combos"]
        assert ev["total_combos"] == 2
        assert ev["passed"] == 1
        assert ev["tradability_long"] == 1


# Backward-compat shim


class TestBackwardCompatShim:
    """_passes_rate_prefilter is preserved for external callers/tests."""

    def test_passes_when_all_thresholds_met(self):
        from bot.domain.services.rate_persistence import RateStatistics

        cfg = _filter_cfg(min_apr_frac="0.1", min_stability="0.5", min_history_h="24")
        stats = RateStatistics(
            avg_spread_apr_3d=AnnualRate.from_fraction("0.5"),
            avg_spread_apr_7d=AnnualRate.from_fraction("0.5"),
            stability_3d=Ratio.from_fraction("0.8"),
            stability_7d=Ratio.from_fraction("0.8"),
            current_spread=None,
            streak_hours=Decimal(0),
            max_negative_streak_h=Decimal(0),
            spread_decay_4h=Ratio.zero(),
            total_samples=10,
            data_hours=Decimal(48),
        )
        assert ScanOpportunitiesUseCase._passes_rate_prefilter(stats, cfg) is True
        assert ScanOpportunitiesUseCase._rate_prefilter_reason(stats, cfg) is None

    def test_reason_attribution_low_avg(self):
        from bot.domain.services.rate_persistence import RateStatistics

        cfg = _filter_cfg(min_apr_frac="5.0")
        stats = RateStatistics(
            avg_spread_apr_3d=AnnualRate.from_fraction("0.1"),
            avg_spread_apr_7d=AnnualRate.from_fraction("0.1"),
            stability_3d=Ratio.from_fraction("0.8"),
            stability_7d=Ratio.from_fraction("0.8"),
            current_spread=None,
            streak_hours=Decimal(0),
            max_negative_streak_h=Decimal(0),
            spread_decay_4h=Ratio.zero(),
            total_samples=10,
            data_hours=Decimal(48),
        )
        assert ScanOpportunitiesUseCase._passes_rate_prefilter(stats, cfg) is False
        assert ScanOpportunitiesUseCase._rate_prefilter_reason(stats, cfg) == "low_avg_spread"


class TestMarketListStabilityGate:
    """Pairs touching a collapsed-list venue are dropped in phase 1 - entry-only; a healthy scan is
    untouched.
    """

    @pytest.mark.asyncio
    async def test_unstable_venue_drops_the_pair_and_counts(self, captured_logs):
        from bot.infrastructure.market_data.market_stability import (
            MarketListStabilityRegistry,
        )

        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        reg = MarketListStabilityRegistry()
        reg.report_load("binance", previous_count=969, new_count=7)

        uc = _build(rates=rates, gateways=gateways, market_stability=reg)
        result = await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        assert result.ranked == ()
        ev = _attribution_event(captured_logs)
        # aster is the long leg and checked first; binance (short) carries the
        # collapse here.
        assert ev["market_list_unstable_short"] == 1
        assert ev["market_list_unstable_long"] == 0
        assert ev["passed"] == 0

    @pytest.mark.asyncio
    async def test_unstable_long_leg_counted_separately(self, captured_logs):
        from bot.infrastructure.market_data.market_stability import (
            MarketListStabilityRegistry,
        )

        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        reg = MarketListStabilityRegistry()
        reg.report_load("aster", previous_count=500, new_count=3)

        uc = _build(rates=rates, gateways=gateways, market_stability=reg)
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        ev = _attribution_event(captured_logs)
        assert ev["market_list_unstable_long"] == 1
        assert ev["market_list_unstable_short"] == 0

    @pytest.mark.asyncio
    async def test_recovered_venue_passes_again(self, captured_logs):
        from bot.infrastructure.market_data.market_stability import (
            STABLE_LOADS_TO_RECOVER,
            MarketListStabilityRegistry,
        )

        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        reg = MarketListStabilityRegistry()
        reg.report_load("binance", previous_count=969, new_count=7)
        for _ in range(STABLE_LOADS_TO_RECOVER):
            reg.report_load("binance", previous_count=969, new_count=969)

        uc = _build(rates=rates, gateways=gateways, market_stability=reg)
        result = await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        assert len(result.ranked) == 1
        ev = _attribution_event(captured_logs)
        assert ev["market_list_unstable_short"] == 0


class TestFunnelFitsTheCollector:
    """The breakdown ships as one field, not one per counter."""

    @pytest.mark.asyncio
    async def test_per_pair_is_one_json_field_covering_every_pair(self, captured_logs):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)
        pair2 = ExchangePair(
            long_exchange=Exchange("binance"),
            short_exchange=Exchange("aster"),
            dex_side=ExchangeKind.DEX,
        )

        uc = _build(rates=rates, gateways=gateways)
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(), pair2),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        # one field: a nested dict here becomes per_pair.<pair>.<counter> at
        # the collector and blows the 1000-field cap on the live venue list.
        assert isinstance(ev["per_pair"], str)
        decoded = json.loads(ev["per_pair"])
        assert set(decoded) == {"aster/binance", "binance/aster"}
        assert decoded["aster/binance"]["passed"] == 1
        # The pair that dropped everything keeps its row - measured-and-empty
        # must stay distinguishable from never-scanned.
        assert decoded["binance/aster"]["passed"] == 0
        assert ev["per_pair_pairs"] == 2


class _PendingOnVenue:
    """PendingDelistings fake: blocks one (symbol, venue)."""

    def __init__(self, symbol: str, exchange: str) -> None:
        self._key = (symbol, exchange)

    def blocks(self, symbol, exchange) -> bool:
        return (str(symbol), str(exchange)) == self._key


class TestPendingDelistingGuard:
    """An announced delisting refuses the entry days before the market list ever flips."""

    @pytest.mark.asyncio
    async def test_announced_venue_is_refused_and_counted(self, captured_logs):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        uc = _build(rates=rates, gateways=gateways)
        uc._pending_delistings = _PendingOnVenue("BTCUSDT", "binance")
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["passed"] == 0
        # aster/binance pair: binance is the SHORT leg here.
        assert ev["pending_delisting_short"] == 1
        assert ev["pending_delisting_long"] == 0

    @pytest.mark.asyncio
    async def test_long_leg_announcement_counts_on_its_own_axis(self, captured_logs):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        uc = _build(rates=rates, gateways=gateways)
        uc._pending_delistings = _PendingOnVenue("BTCUSDT", "aster")
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["pending_delisting_long"] == 1
        assert ev["passed"] == 0

    @pytest.mark.asyncio
    async def test_default_null_object_blocks_nothing(self, captured_logs):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _wire_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        uc = _build(rates=rates, gateways=gateways)
        await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )

        ev = _attribution_event(captured_logs)
        assert ev["passed"] == 1
        assert ev["pending_delisting_long"] == 0
        assert ev["pending_delisting_short"] == 0


class TestDroppedCounts:
    """What the scan hands on: one count per reason, both legs together."""

    @pytest.mark.asyncio
    async def test_both_legs_and_both_stages_add_up(self):
        rates = FakeRateRepository()
        gateways = {
            venue: FakeExchangeGateway(exchange_name=venue) for venue in (Exchange("aster"), Exchange("binance"))
        }
        good, no_long, no_short = Symbol("BTCUSDT"), Symbol("ETHUSDT"), Symbol("SOLUSDT")
        _wire_profitable_pair(symbol=good, rates=rates, gateways=gateways)
        tradability = _StubTradability({(no_long, Exchange("aster")), (no_short, Exchange("binance"))})

        request = ScanRequest(
            symbols=(good, no_long, no_short),
            exchange_pairs=(_aster_binance_pair(),),
            notional_usd=Decimal(400),
            notional_qty=Quantity(Decimal("0.01")),
        )
        result = await _build(rates=rates, gateways=gateways, tradability=tradability).execute(request)
        assert (result.coins, result.venue_pairs, len(result.ranked)) == (3, 1, 1)
        assert result.dropped == {"tradability": 2}

        # The same coin again, under a cap only the second stage applies.
        capped = replace(_filter_cfg(), max_avg_spread_3d_apr=AnnualRate.from_fraction("0.6"))
        result = await _build(rates=rates, gateways=gateways, tradability=tradability, filter_cfg=capped).execute(
            request
        )
        assert result.dropped == {"tradability": 2, "high_avg_spread": 1}

    @pytest.mark.asyncio
    async def test_nothing_left_after_the_first_stage(self):
        gateways = {
            venue: FakeExchangeGateway(exchange_name=venue) for venue in (Exchange("aster"), Exchange("binance"))
        }
        coin = Symbol("BTCUSDT")
        tradability = _StubTradability({(coin, Exchange("aster"))})
        result = await _build(rates=FakeRateRepository(), gateways=gateways, tradability=tradability).execute(
            ScanRequest(
                symbols=(coin,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        assert (result.ranked, result.dropped) == ((), {"tradability": 1})
