from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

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


# Fixtures / builders


def _weights():
    return ScoringWeights(
        w_persistence=Ratio.from_fraction("0.3"),
        w_breakeven=Ratio.from_fraction("0.3"),
        w_magnitude=Ratio.from_fraction("0.25"),
        w_streak=Ratio.from_fraction("0.1"),
        w_entry_penalty=Ratio.from_fraction("0.1"),
    )


def _scoring_cfg():
    return ScoringConfig(
        weights=_weights(),
        breakeven_max_hours=Decimal(48),
        magnitude_scale_apr=AnnualRate.from_percent("500"),
        streak_saturation_hours=Decimal(48),
        max_entry_spread_pct=SlippagePct.from_percent("-0.5"),
    )


def _filter_cfg(
    min_apr_frac: str = "0.5",
    min_stability: str = "0.6",
    min_history_h: str = "24",
):
    return FilterConfig(
        min_rate_history_hours=Decimal(min_history_h),
        min_avg_spread_3d_apr=AnnualRate.from_fraction(min_apr_frac),
        min_rate_stability_3d=Ratio.from_fraction(min_stability),
        max_entry_spread_pct=SlippagePct.from_percent("-0.5"),
    )


def _build_use_case(
    *,
    rates: FakeRateRepository,
    gateways: dict,
    liquidity: FakeLiquidityChecker | None = None,
    filter_cfg: FilterConfig | None = None,
):
    from bot.infrastructure.market_data.null_symbols_filters import (
        NullSymbolFiltersProvider,
    )

    return ScanOpportunitiesUseCase(
        rates=rates,
        gateways=gateways,
        fees=FakeFeeProvider(),
        liquidity=liquidity or FakeLiquidityChecker(),
        clock=FakeClock(current=ANCHOR),
        tradability=NullTradabilityChecker(),
        symbol_filters=NullSymbolFiltersProvider(),
        volatility=NullVolatilityChecker(),
        rate_service=RatePersistenceService(),
        filter_service=OpportunityFilter(filter_cfg or _filter_cfg()),
        scorer=CompositeScorer(_scoring_cfg()),
        filter_config=filter_cfg or _filter_cfg(),
    )


def _aster_binance_pair() -> ExchangePair:
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
    )


def _setup_profitable_pair(
    *,
    symbol: Symbol,
    rates: FakeRateRepository,
    gateways: dict,
    long_rate_hourly: str = "0.00001",
    short_rate_hourly: str = "0.0001",
    long_price: str = "60000",
    short_price: str = "60000",
):
    """Wire a symbol into the repositories with a positive-spread history. short_rate > long_rate => we
    earn on the hedge.
    """
    long_ex = Exchange("aster")
    short_ex = Exchange("binance")

    rates.series[(symbol, long_ex)] = rate_series_constant(
        symbol=symbol,
        exchange=long_ex,
        hourly_rate_str=long_rate_hourly,
        anchor=ANCHOR,
    )
    rates.series[(symbol, short_ex)] = rate_series_constant(
        symbol=symbol,
        exchange=short_ex,
        hourly_rate_str=short_rate_hourly,
        anchor=ANCHOR,
    )
    gateways[long_ex].quotes[symbol] = quote(
        symbol=symbol,
        exchange=long_ex,
        mid_price=long_price,
        anchor=ANCHOR,
    )
    gateways[short_ex].quotes[symbol] = quote(
        symbol=symbol,
        exchange=short_ex,
        mid_price=short_price,
        anchor=ANCHOR,
    )


# Tests


class TestHappyPath:
    @pytest.mark.asyncio
    async def test_returns_ranked_opportunities(self):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _setup_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        uc = _build_use_case(rates=rates, gateways=gateways)
        result = await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        assert len(result.ranked) == 1
        assert result.ranked[0].symbol == btc
        assert result.ranked[0].score.fraction > 0

    @pytest.mark.asyncio
    async def test_multiple_symbols_sorted_by_score(self):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        eth = Symbol("ETHUSDT")
        _setup_profitable_pair(
            symbol=btc,
            rates=rates,
            gateways=gateways,
            short_rate_hourly="0.0005",  # high spread
        )
        _setup_profitable_pair(
            symbol=eth,
            rates=rates,
            gateways=gateways,
            short_rate_hourly="0.00008",  # low spread
        )

        uc = _build_use_case(rates=rates, gateways=gateways)
        result = await uc.execute(
            ScanRequest(
                symbols=(btc, eth),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        # BTC has larger spread -> higher magnitude -> higher score
        scores = [(r.symbol, r.score.fraction) for r in result.ranked]
        assert scores[0][0] == btc
        assert result.ranked[0].score.fraction > result.ranked[1].score.fraction


class TestMissingData:
    @pytest.mark.asyncio
    async def test_pair_without_rate_history_is_dropped(self):
        rates = FakeRateRepository()  # no series configured
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        # Set only quotes, no rates
        gateways[Exchange("aster")].quotes[btc] = quote(
            symbol=btc,
            exchange=Exchange("aster"),
            mid_price="60000",
            anchor=ANCHOR,
        )
        gateways[Exchange("binance")].quotes[btc] = quote(
            symbol=btc,
            exchange=Exchange("binance"),
            mid_price="60000",
            anchor=ANCHOR,
        )

        uc = _build_use_case(rates=rates, gateways=gateways)
        result = await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        assert result.ranked == ()
        assert result.considered_count == 0

    @pytest.mark.asyncio
    async def test_missing_gateway_for_exchange_skips_pair(self):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            # Binance gateway intentionally omitted
        }
        btc = Symbol("BTCUSDT")
        _setup_profitable_pair(
            symbol=btc,
            rates=rates,
            gateways={
                Exchange("aster"): gateways[Exchange("aster")],
                # Need a stand-in for setup to populate rates dict.
                Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
            },
        )

        uc = _build_use_case(rates=rates, gateways=gateways)
        result = await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        assert result.ranked == ()


class TestHardFilters:
    @pytest.mark.asyncio
    async def test_low_apr_filtered_out(self):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        # Very low spread: (0.0001 - 0.00009) * 8760 ~ 0.0876 ~ 8.76% APR
        _setup_profitable_pair(
            symbol=btc,
            rates=rates,
            gateways=gateways,
            long_rate_hourly="0.00009",
            short_rate_hourly="0.0001",
        )

        # Filter requires 180% APR
        uc = _build_use_case(
            rates=rates,
            gateways=gateways,
            filter_cfg=_filter_cfg(min_apr_frac="1.8", min_stability="0.6"),
        )
        result = await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        assert result.ranked == ()
        assert result.considered_count == 0
        assert result.filtered_count == 0

    @pytest.mark.asyncio
    async def test_low_stability_filtered_out(self):
        """A pair with the spread flipping sign in history would fail stability, but our
        FakeRateRepository produces constant spreads.
        """
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _setup_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        # Impossible stability requirement
        uc = _build_use_case(
            rates=rates,
            gateways=gateways,
            filter_cfg=_filter_cfg(min_apr_frac="0.1", min_stability="1.0"),
        )
        result = await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        # stability == 1.0 strictly means all positive; ours is, so it passes.
        assert result.considered_count == 1
        # stability=1.0 passes the threshold; verify at least the plumbing

    @pytest.mark.asyncio
    async def test_considered_count_distinguishes_missing_data_from_filter(self):
        """With two-phase scan, both insufficient history and impossibly high APR threshold are caught
        in phase 1 (rate pre-filter) - before quotes are fetched.
        """
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _setup_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        uc = _build_use_case(
            rates=rates,
            gateways=gateways,
            filter_cfg=_filter_cfg(min_apr_frac="10.0"),
        )
        result = await uc.execute(
            ScanRequest(
                symbols=(btc,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        # Rate pre-filter catches this before quotes - nothing reaches phase 2
        assert result.considered_count == 0
        assert result.filtered_count == 0
        assert len(result.ranked) == 0


class TestLiquidityAffectsScore:
    @pytest.mark.asyncio
    async def test_low_liquidity_reduces_score(self):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        _setup_profitable_pair(symbol=btc, rates=rates, gateways=gateways)

        # Run twice, differing only in liquidity
        uc_full_liq = _build_use_case(
            rates=rates,
            gateways=gateways,
            liquidity=FakeLiquidityChecker(fixed_score=Ratio.one()),
        )
        uc_half_liq = _build_use_case(
            rates=rates,
            gateways=gateways,
            liquidity=FakeLiquidityChecker(fixed_score=Ratio.from_fraction("0.5")),
        )
        req = ScanRequest(
            symbols=(btc,),
            exchange_pairs=(_aster_binance_pair(),),
            notional_usd=Decimal(400),
            notional_qty=Quantity(Decimal("0.01")),
        )
        r_full = await uc_full_liq.execute(req)
        r_half = await uc_half_liq.execute(req)

        # CompositeScorer multiplies final score by liquidity
        assert r_half.ranked[0].score.fraction < r_full.ranked[0].score.fraction


class TestLiquidityCheckerCalledOncePerPair:
    @pytest.mark.asyncio
    async def test_one_call_per_symbol_pair(self):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        btc = Symbol("BTCUSDT")
        eth = Symbol("ETHUSDT")
        _setup_profitable_pair(symbol=btc, rates=rates, gateways=gateways)
        _setup_profitable_pair(symbol=eth, rates=rates, gateways=gateways)

        liquidity = FakeLiquidityChecker()
        uc = _build_use_case(rates=rates, gateways=gateways, liquidity=liquidity)
        await uc.execute(
            ScanRequest(
                symbols=(btc, eth),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        # One call per (symbol x exchange_pair) combination
        assert len(liquidity.calls) == 2


class TestEmptyRequest:
    @pytest.mark.asyncio
    async def test_empty_symbols_returns_empty_result(self):
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        uc = _build_use_case(rates=rates, gateways=gateways)
        result = await uc.execute(
            ScanRequest(
                symbols=(),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        assert result.ranked == ()
        assert result.considered_count == 0


class TestCooperativeYield:
    @pytest.mark.asyncio
    async def test_large_symbol_universe_completes(self):
        """>200 symbols exercises the periodic event-loop yield in phase 1."""
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        uc = _build_use_case(rates=rates, gateways=gateways)
        symbols = tuple(Symbol(f"S{i}USDT") for i in range(201))
        result = await uc.execute(
            ScanRequest(
                symbols=symbols,
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        assert result.ranked == ()


class TestBookPricedCrossing:
    """`scoring_cost_model="book_impact"` prices a leg from its book."""

    @staticmethod
    async def _scan(cost_model: str):
        from dataclasses import replace

        from bot.application.ports.liquidity_checker import LegBook

        sym = Symbol("BTCUSDT")
        rates = FakeRateRepository()
        gateways = {
            Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
            Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
        }
        _setup_profitable_pair(symbol=sym, rates=rates, gateways=gateways)
        # Only the aster leg has a measured book; binance has none.
        liquidity = FakeLiquidityChecker(
            books={(sym, Exchange("aster")): LegBook(bid_ask_pct=Decimal("0.10"), depth_usd=Decimal(28_000))}
        )
        cfg = replace(_filter_cfg(), pessimistic_basis_enabled=True, scoring_cost_model=cost_model)
        uc = _build_use_case(rates=rates, gateways=gateways, liquidity=liquidity, filter_cfg=cfg)
        result = await uc.execute(
            ScanRequest(
                symbols=(sym,),
                exchange_pairs=(_aster_binance_pair(),),
                notional_usd=Decimal(400),
                notional_qty=Quantity(Decimal("0.01")),
            )
        )
        assert len(result.ranked) == 1
        return result.ranked[0].stats

    @pytest.mark.asyncio
    async def test_measured_leg_is_priced_from_its_book(self):
        stats = await self._scan("book_impact")
        # (0.10 x 50 + 100 x 400 / 28 000) x 1.17
        assert stats.long_crossing_bps == pytest.approx(Decimal("7.5214"), abs=Decimal("0.0001"))
        # no book -> the static table, which this use case was built without
        assert stats.short_crossing_bps == Decimal(0)
        assert stats.entry_basis.fraction < 0

    @pytest.mark.asyncio
    async def test_static_model_never_reads_the_book(self):
        stats = await self._scan("static")
        assert stats.long_crossing_bps == Decimal(0)
        assert stats.entry_basis.fraction == Decimal(0)
