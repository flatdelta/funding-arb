"""End-to-end integration test: full trading cycle on fake ports."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.use_cases.accrue_funding import AccrueFundingUseCase
from bot.application.use_cases.close_position import (
    Closed,
    ClosePositionUseCase,
    CloseRequest,
)
from bot.application.use_cases.evaluate_exits import EvaluateExitsUseCase
from bot.application.use_cases.open_position import (
    Opened,
    OpenPositionUseCase,
    OpenRequest,
)
from bot.application.use_cases.scan_opportunities import (
    ScanOpportunitiesUseCase,
    ScanRequest,
)
from bot.domain.services.composite_scorer import CompositeScorer
from bot.domain.services.config import (
    ExitConfig,
    FilterConfig,
    ScoringConfig,
    ScoringWeights,
)
from bot.domain.services.entry_validator import EntryValidator
from bot.domain.services.exit_policy import ExitPolicy
from bot.domain.services.liquidation_policy import LiquidationPolicy
from bot.domain.services.opportunity_filter import OpportunityFilter
from bot.domain.services.rate_persistence import RatePersistenceService
from bot.domain.value_objects.money import Money, Quantity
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
from bot.infrastructure.market_data.null_symbols_filters import NullSymbolFiltersProvider
from bot.infrastructure.market_data.null_tradability_checker import NullTradabilityChecker
from bot.infrastructure.volatility.null_volatility_checker import NullVolatilityChecker
from bot.tests.unit.application._fakes.builders import quote, rate_series_constant
from bot.tests.unit.application._fakes.ports import (
    FakeClock,
    FakeEventBus,
    FakeExchangeGateway,
    FakeFeeProvider,
    FakeFundingLedger,
    FakeLiquidityChecker,
    FakeNotifier,
    FakePositionRepository,
    FakeRateRepository,
    FakeTradeRepository,
    FakeWatermarkStore,
    make_uow_factory,
)


ANCHOR = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)


def _pair():
    return ExchangePair(
        long_exchange=Exchange("aster"),
        short_exchange=Exchange("binance"),
        dex_side=ExchangeKind.DEX,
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


def _filter_cfg():
    return FilterConfig(
        min_rate_history_hours=Decimal(24),
        min_avg_spread_3d_apr=AnnualRate.from_fraction("0.5"),
        min_rate_stability_3d=Ratio.from_fraction("0.6"),
        max_entry_spread_pct=SlippagePct.from_percent("-0.5"),
    )


def _exit_cfg(*, max_hold_days: str = "7"):
    return ExitConfig(
        hard_stop_loss_pct=Ratio.from_fraction("0.1"),
        min_hold_apr_24h=AnnualRate.from_fraction("0.2"),
        inversion_grace_hours=Decimal(4),
        bleeding_min_hold_hours=Decimal(14),
        rolling_funding_hours=Decimal(0),
        max_hold_days=Decimal(max_hold_days),
        opportunity_cost_ratio=Decimal("1.5"),
    )


def _validator():
    return EntryValidator(
        filter_config=_filter_cfg(),
        min_score=Ratio.from_fraction("0.3"),
        min_liquidity=Ratio.from_fraction("0.5"),
        live_basis_slippage_tolerance=SlippagePct.from_percent("0.5"),
    )


@pytest.mark.asyncio
async def test_full_cycle_scan_open_accrue_exit_close():
    # Infrastructure fakes
    positions = FakePositionRepository()
    trades = FakeTradeRepository()
    rates = FakeRateRepository()
    gateways = {
        Exchange("aster"): FakeExchangeGateway(exchange_name=Exchange("aster")),
        Exchange("binance"): FakeExchangeGateway(exchange_name=Exchange("binance")),
    }
    ledger = FakeFundingLedger()
    watermarks = FakeWatermarkStore()
    notifier = FakeNotifier()
    event_bus = FakeEventBus()

    btc = Symbol("BTCUSDT")

    # Set up profitable history up to scan time
    rates.series[(btc, Exchange("aster"))] = rate_series_constant(
        symbol=btc,
        exchange=Exchange("aster"),
        hourly_rate_str="0.00002",
        anchor=ANCHOR,
    )
    rates.series[(btc, Exchange("binance"))] = rate_series_constant(
        symbol=btc,
        exchange=Exchange("binance"),
        hourly_rate_str="0.0001",
        anchor=ANCHOR,
    )
    gateways[Exchange("aster")].quotes[btc] = quote(
        symbol=btc,
        exchange=Exchange("aster"),
        mid_price="60000",
        anchor=ANCHOR,
    )
    gateways[Exchange("binance")].quotes[btc] = quote(
        symbol=btc,
        exchange=Exchange("binance"),
        mid_price="60010",
        anchor=ANCHOR,
    )

    clock = FakeClock(current=ANCHOR)

    # Step 1: scan
    scan_uc = ScanOpportunitiesUseCase(
        rates=rates,
        gateways=gateways,
        fees=FakeFeeProvider(),
        volatility=NullVolatilityChecker(),
        liquidity=FakeLiquidityChecker(),
        clock=clock,
        tradability=NullTradabilityChecker(),
        symbol_filters=NullSymbolFiltersProvider(),
        rate_service=RatePersistenceService(),
        filter_service=OpportunityFilter(_filter_cfg()),
        scorer=CompositeScorer(_scoring_cfg()),
        filter_config=_filter_cfg(),
    )
    scan_result = await scan_uc.execute(
        ScanRequest(
            symbols=(btc,),
            exchange_pairs=(_pair(),),
            notional_usd=Decimal(600),
            notional_qty=Quantity(Decimal("0.01")),
        )
    )
    assert len(scan_result.ranked) == 1
    top = scan_result.ranked[0]

    # Step 2: open
    open_uc = OpenPositionUseCase(
        uow_factory=make_uow_factory(positions, trades),
        gateways=gateways,
        event_bus=event_bus,
        notifier=notifier,
        clock=clock,
        validator=_validator(),
        fee_provider=FakeFeeProvider(),
        positions=positions,
        max_positions=10,
        symbol_filters=NullSymbolFiltersProvider(),
    )
    open_decision = await open_uc.execute(
        OpenRequest(
            opportunity=top,
            quantity=Quantity(Decimal("0.01")),
            live_entry_basis=top.stats.entry_basis,
            live_spread_hourly=top.stats.current_spread.hourly,
            min_live_spread_hourly=Decimal("0.00001"),
        )
    )
    assert isinstance(open_decision, Opened)
    position_id = open_decision.position.id
    assert len(await positions.list_open()) == 1

    # Step 3: accrue funding
    clock.current = ANCHOR + timedelta(hours=8)
    gateways[Exchange("binance")].funding_payments[btc] = Money.usd("3.0")

    accrue_uc = AccrueFundingUseCase(
        uow_factory=make_uow_factory(positions, trades),
        positions=positions,
        gateways=gateways,
        ledger=ledger,
        event_bus=event_bus,
        clock=clock,
    )
    accrue_result = await accrue_uc.execute()
    assert accrue_result.accrued_count == 1
    fresh = await positions.get(position_id)
    assert fresh.funding_received.amount == Decimal("3.0")

    # Step 4: evaluate exits (should hold)
    # Rebuild rate series up to the new clock time (8h later)
    rates.series[(btc, Exchange("aster"))] = rate_series_constant(
        symbol=btc,
        exchange=Exchange("aster"),
        hourly_rate_str="0.00002",
        anchor=clock.current,
    )
    rates.series[(btc, Exchange("binance"))] = rate_series_constant(
        symbol=btc,
        exchange=Exchange("binance"),
        hourly_rate_str="0.0001",
        anchor=clock.current,
    )
    evaluate_uc = EvaluateExitsUseCase(
        positions=positions,
        rates=rates,
        gateways=gateways,
        fees=FakeFeeProvider(),
        liquidity=FakeLiquidityChecker(),
        watermarks=watermarks,
        clock=clock,
        rate_service=RatePersistenceService(),
        exit_policy=ExitPolicy(_exit_cfg()),
        liquidation_policy=LiquidationPolicy(leverage=Decimal(3)),
        position_size_usd=Decimal(600),
    )
    first_eval = await evaluate_uc.execute()
    assert len(first_eval.evaluations) == 1
    assert not first_eval.evaluations[0].decision.should_exit

    # Step 5: time passes far enough to trigger MAX_HOLD
    clock.current = ANCHOR + timedelta(days=10)
    rates.series[(btc, Exchange("aster"))] = rate_series_constant(
        symbol=btc,
        exchange=Exchange("aster"),
        hourly_rate_str="0.00002",
        anchor=clock.current,
    )
    rates.series[(btc, Exchange("binance"))] = rate_series_constant(
        symbol=btc,
        exchange=Exchange("binance"),
        hourly_rate_str="0.0001",
        anchor=clock.current,
    )
    second_eval = await evaluate_uc.execute()
    assert second_eval.evaluations[0].decision.should_exit
    from bot.domain.entities.position_types import ExitReason

    reason = second_eval.evaluations[0].decision.reason
    assert reason is ExitReason.MAX_HOLD_EXCEEDED

    # Step 6: close
    close_uc = ClosePositionUseCase(
        uow_factory=make_uow_factory(positions, trades),
        gateways=gateways,
        event_bus=event_bus,
        notifier=notifier,
        clock=clock,
        fee_provider=FakeFeeProvider(),
    )
    close_decision = await close_uc.execute(CloseRequest(position_id=position_id, reason=reason))
    assert isinstance(close_decision, Closed)
    # Trade journal has one record
    assert len(trades.appended) == 1
    # No open positions remain
    assert await positions.list_open() == []
    # Closed position visible in the list
    from bot.domain.entities.position_types import PositionState

    closed = await positions.list_by_state(PositionState.CLOSED)
    assert len(closed) == 1
    realized = closed[0].realized_pnl().amount
    fees = closed[0].fees_paid.amount
    funding = closed[0].funding_received.amount
    # Net identity: realized = funding + basis - fees.
    assert realized == funding - fees
    assert fees > Decimal(0)  # fees were actually charged on both sides
    assert Decimal("1.7") < realized < Decimal("1.9"), (
        f"Expected realized ~1.8 (funding 3.0 - fees ~1.2), got {realized}"
    )
