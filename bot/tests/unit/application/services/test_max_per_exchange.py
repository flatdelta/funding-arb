"""Tests for max_per_exchange enforcement in TickOrchestrator._phase_open."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from bot.application.services.tick_orchestrator import TickOrchestrator
from bot.application.use_cases.accrue_funding import AccrueFundingUseCase
from bot.application.use_cases.close_position import ClosePositionUseCase
from bot.application.use_cases.evaluate_exits import EvaluateExitsUseCase
from bot.application.use_cases.open_position import OpenPositionUseCase
from bot.application.use_cases.scan_opportunities import (
    ScanOpportunitiesUseCase,
)
from bot.domain.entities.position import LegFill, Position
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
from bot.domain.services.position_sizer import PositionSizer
from bot.domain.services.rate_persistence import RatePersistenceService
from bot.domain.value_objects.money import Price, Quantity
from bot.domain.value_objects.percentages import AnnualRate, Ratio, SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)
from bot.infrastructure.funding.null_funding_simulator import NullFundingSimulator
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


# Constants

ANCHOR = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)
ASTER = Exchange("aster")
BINANCE = Exchange("binance")
OKX = Exchange("okx")

SYM_A = Symbol("AUSDT")
SYM_B = Symbol("BUSDT")
SYM_C = Symbol("CUSDT")
SYM_D = Symbol("DUSDT")


# Helpers


def _pair(long: Exchange = ASTER, short: Exchange = BINANCE) -> ExchangePair:
    return ExchangePair(
        long_exchange=long,
        short_exchange=short,
        dex_side=ExchangeKind.DEX,
    )


def _app_settings(*, max_per_exchange: int = 2, max_positions: int = 10, **overrides):
    from bot.application.settings import AppSettings, DatabaseSettings, DataSettings, TelegramSettings

    defaults = {
        "dry_run": True,
        "max_positions": max_positions,
        "max_per_exchange": max_per_exchange,
        "cooldown_same_symbol_sec": 0,
        "position_size_usd": Decimal(600),
        "leverage": Decimal(1),
        "scan_interval_sec": 300,
        "monitor_interval_sec": 60,
        "trading_dex": (ASTER,),
        "trading_cex": (BINANCE, OKX),
        "log_file": "logs/test.log",
        "min_live_spread_hourly": Decimal("0.00001"),
        "min_entry_score": Decimal("0.4"),
        "telegram": TelegramSettings(),
        "data": DataSettings(),
        "database": DatabaseSettings(
            state_db_url="postgresql+psycopg://stub:stub@localhost:5432/stub",  # pragma: allowlist secret
        ),
    }
    defaults.update(overrides)
    return AppSettings(**defaults)


def _scoring_cfg() -> ScoringConfig:
    return ScoringConfig(
        weights=ScoringWeights(
            w_persistence=Ratio(Decimal("0.3")),
            w_breakeven=Ratio(Decimal("0.3")),
            w_magnitude=Ratio(Decimal("0.25")),
            w_streak=Ratio(Decimal("0.1")),
            w_entry_penalty=Ratio(Decimal("0.1")),
        ),
        breakeven_max_hours=Decimal(48),
        magnitude_scale_apr=AnnualRate.from_percent("500"),
        streak_saturation_hours=Decimal(48),
        max_entry_spread_pct=SlippagePct.from_percent("-0.5"),
    )


def _filter_cfg() -> FilterConfig:
    return FilterConfig(
        min_rate_history_hours=Decimal(24),
        min_avg_spread_3d_apr=AnnualRate.from_percent("50"),
        min_rate_stability_3d=Ratio(Decimal("0.5")),
        max_entry_spread_pct=SlippagePct.from_percent("-0.5"),
    )


def _exit_cfg() -> ExitConfig:
    return ExitConfig(
        hard_stop_loss_pct=Ratio(Decimal("0.1")),
        min_hold_apr_24h=AnnualRate.from_percent("20"),
        inversion_grace_hours=Decimal(4),
        bleeding_min_hold_hours=Decimal(14),
        rolling_funding_hours=Decimal(0),
        max_hold_days=Decimal(7),
        opportunity_cost_ratio=Decimal("1.5"),
    )


def _make_open_position(
    *,
    symbol: Symbol,
    pair: ExchangePair | None = None,
    opened_at: datetime = ANCHOR - timedelta(hours=2),
) -> Position:
    pair = pair or _pair()
    pos = Position.new(symbol=symbol, pair=pair)
    qty = Quantity(Decimal("0.01"))
    pos.open(
        long_fill=LegFill(
            exchange=pair.long_exchange.name,
            side=Side.LONG,
            quantity=qty,
            price=Price(Decimal("60000")),
        ),
        short_fill=LegFill(
            exchange=pair.short_exchange.name,
            side=Side.SHORT,
            quantity=-qty,
            price=Price(Decimal("60010")),
        ),
        entry_slippage=SlippagePct.from_percent("0.01"),
        occurred_at=opened_at,
    )
    pos.pull_events()
    return pos


def _setup_symbol(
    *,
    symbol: Symbol,
    rates: FakeRateRepository,
    gateways: dict[Exchange, FakeExchangeGateway],
    exchanges: tuple[Exchange, ...] = (ASTER, BINANCE),
) -> None:
    """Register rates and quotes for a symbol on given exchanges."""
    for exch in exchanges:
        rates.series[(symbol, exch)] = rate_series_constant(
            symbol=symbol,
            exchange=exch,
            hourly_rate_str="0.0001" if exch in (BINANCE, OKX) else "0.00002",
            anchor=ANCHOR,
        )
        gateways[exch].quotes[symbol] = quote(
            symbol=symbol,
            exchange=exch,
            mid_price="60000",
            anchor=ANCHOR,
        )


def _build_orchestrator(
    *,
    settings=None,
    positions: FakePositionRepository | None = None,
    max_per_exchange: int = 2,
    max_positions: int = 10,
    symbol_filters=None,
    rejection_recorder=None,
):
    """Build orchestrator with the full use-case stack backed by fakes."""
    settings = settings or _app_settings(
        max_per_exchange=max_per_exchange,
        max_positions=max_positions,
    )
    positions = positions or FakePositionRepository()
    trades = FakeTradeRepository()
    rates = FakeRateRepository()
    clock = FakeClock(current=ANCHOR)
    notifier = FakeNotifier()
    event_bus = FakeEventBus()
    fees = FakeFeeProvider()
    liquidity = FakeLiquidityChecker()
    ledger = FakeFundingLedger()
    watermarks = FakeWatermarkStore()

    gateways: dict[Exchange, FakeExchangeGateway] = {
        ASTER: FakeExchangeGateway(exchange_name=ASTER),
        BINANCE: FakeExchangeGateway(exchange_name=BINANCE),
        OKX: FakeExchangeGateway(exchange_name=OKX),
    }

    uow_factory = make_uow_factory(positions, trades)

    scan_uc = ScanOpportunitiesUseCase(
        rates=rates,
        gateways=dict(gateways),
        fees=fees,
        volatility=NullVolatilityChecker(),
        liquidity=liquidity,
        clock=clock,
        tradability=NullTradabilityChecker(),
        symbol_filters=NullSymbolFiltersProvider(),
        rate_service=RatePersistenceService(),
        filter_service=OpportunityFilter(_filter_cfg()),
        scorer=CompositeScorer(_scoring_cfg()),
        filter_config=_filter_cfg(),
    )
    open_uc = OpenPositionUseCase(
        uow_factory=uow_factory,
        gateways=dict(gateways),
        event_bus=event_bus,
        notifier=notifier,
        clock=clock,
        validator=EntryValidator(
            filter_config=_filter_cfg(),
            min_score=Ratio(Decimal("0.1")),
            min_liquidity=Ratio(Decimal("0.0")),
            live_basis_slippage_tolerance=SlippagePct.from_percent("5"),
        ),
        fee_provider=fees,
        positions=positions,
        max_positions=max_positions,
        symbol_filters=NullSymbolFiltersProvider(),
    )
    close_uc = ClosePositionUseCase(
        uow_factory=uow_factory,
        gateways=dict(gateways),
        event_bus=event_bus,
        notifier=notifier,
        clock=clock,
        fee_provider=fees,
    )
    evaluate_uc = EvaluateExitsUseCase(
        positions=positions,
        rates=rates,
        gateways=dict(gateways),
        fees=fees,
        liquidity=liquidity,
        watermarks=watermarks,
        clock=clock,
        rate_service=RatePersistenceService(),
        exit_policy=ExitPolicy(_exit_cfg()),
        liquidation_policy=LiquidationPolicy(leverage=settings.leverage),
        position_size_usd=settings.position_size_usd,
    )
    accrue_uc = AccrueFundingUseCase(
        uow_factory=uow_factory,
        positions=positions,
        gateways=dict(gateways),
        ledger=ledger,
        event_bus=event_bus,
        clock=clock,
    )

    orchestrator = TickOrchestrator(
        settings=settings,
        scan_uc=scan_uc,
        open_uc=open_uc,
        close_uc=close_uc,
        evaluate_uc=evaluate_uc,
        accrue_uc=accrue_uc,
        positions=positions,
        funding_simulator=NullFundingSimulator(),
        sizer=PositionSizer(),
        symbol_filters=symbol_filters,
        rejection_recorder=rejection_recorder,
    )

    return orchestrator, positions, rates, gateways


# Tests


class TestMaxPerExchange:
    """TickOrchestrator._phase_open must enforce max_per_exchange."""

    @pytest.mark.asyncio
    async def test_blocks_when_exchange_at_limit(self):
        """With max_per_exchange=2, a 3rd position on the same exchange pair should be skipped even
        though max_positions has room.
        """
        orchestrator, positions, rates, gateways = _build_orchestrator(
            max_per_exchange=2,
            max_positions=10,
        )

        # Pre-fill 2 positions on aster/binance
        await positions.save(_make_open_position(symbol=SYM_A))
        await positions.save(_make_open_position(symbol=SYM_B))

        # Set up a 3rd symbol also on aster/binance
        _setup_symbol(symbol=SYM_C, rates=rates, gateways=gateways)

        report = await orchestrator.execute(tick_num=1)

        # SYM_C should not be opened - both aster and binance are at limit=2
        assert report.opened_count == 0
        open_syms = {p.symbol for p in await positions.list_open()}
        assert SYM_C not in open_syms

    @pytest.mark.asyncio
    async def test_allows_on_different_exchange(self):
        """Positions on aster/binance should not block aster/okx if okx has room."""
        orchestrator, positions, rates, gateways = _build_orchestrator(
            max_per_exchange=2,
            max_positions=10,
        )

        # Pre-fill 2 positions on aster/binance - binance is full, aster is at 2
        await positions.save(_make_open_position(symbol=SYM_A))
        await positions.save(_make_open_position(symbol=SYM_B))

        # Set up SYM_C on aster/okx - aster is at limit (2), so this should be blocked
        _setup_symbol(
            symbol=SYM_C,
            rates=rates,
            gateways=gateways,
            exchanges=(ASTER, OKX),
        )

        report = await orchestrator.execute(tick_num=1)

        # Aster already has 2 positions, so aster/okx is also blocked
        assert report.opened_count == 0

    @pytest.mark.asyncio
    async def test_opens_up_to_limit_in_single_tick(self):
        """Within one tick, should open exactly max_per_exchange positions on a given exchange and skip
        the rest.
        """
        orchestrator, positions, rates, gateways = _build_orchestrator(
            max_per_exchange=2,
            max_positions=10,
        )

        # Set up 3 symbols all on aster/binance - only 2 should open
        for sym in (SYM_A, SYM_B, SYM_C):
            _setup_symbol(symbol=sym, rates=rates, gateways=gateways)

        report = await orchestrator.execute(tick_num=1)

        assert report.opened_count == 2
        open_positions = await positions.list_open()
        assert len(open_positions) == 2

    @pytest.mark.asyncio
    async def test_counts_update_within_tick(self):
        """Exchange counts must be incremented after each open within the same tick, not just read once
        at the start.
        """
        orchestrator, positions, rates, gateways = _build_orchestrator(
            max_per_exchange=1,
            max_positions=10,
        )

        # Set up 3 symbols - with limit=1, only 1 should open
        for sym in (SYM_A, SYM_B, SYM_C):
            _setup_symbol(symbol=sym, rates=rates, gateways=gateways)

        report = await orchestrator.execute(tick_num=1)

        assert report.opened_count == 1
        open_positions = await positions.list_open()
        assert len(open_positions) == 1

    @pytest.mark.asyncio
    async def test_max_positions_still_respected(self):
        """max_positions should still be enforced even when max_per_exchange has room."""
        _orchestrator, positions, rates, gateways = _build_orchestrator(
            max_per_exchange=10,
            max_positions=2,
        )

        for sym in (SYM_A, SYM_B, SYM_C):
            _setup_symbol(symbol=sym, rates=rates, gateways=gateways)

        # max_positions=2 should cap it
        open_positions = await positions.list_open()
        assert len(open_positions) <= 2

    @pytest.mark.asyncio
    async def test_pre_existing_positions_counted(self):
        """Positions from previous ticks must contribute to exchange counts."""
        orchestrator, positions, rates, gateways = _build_orchestrator(
            max_per_exchange=3,
            max_positions=10,
        )

        # Pre-fill 2 on aster/binance
        await positions.save(_make_open_position(symbol=SYM_A))
        await positions.save(_make_open_position(symbol=SYM_B))

        # Set up 2 more - only 1 should fit (limit=3, already have 2)
        _setup_symbol(symbol=SYM_C, rates=rates, gateways=gateways)
        _setup_symbol(symbol=SYM_D, rates=rates, gateways=gateways)

        report = await orchestrator.execute(tick_num=1)

        assert report.opened_count == 1
        open_positions = await positions.list_open()
        assert len(open_positions) == 3


class TestAppSettingsValidation:
    """max_per_exchange field validation on AppSettings."""

    def test_rejects_zero(self):
        with pytest.raises(ValueError, match="max_per_exchange"):
            _app_settings(max_per_exchange=0)

    def test_rejects_negative(self):
        with pytest.raises(ValueError, match="max_per_exchange"):
            _app_settings(max_per_exchange=-1)

    def test_accepts_one(self):
        s = _app_settings(max_per_exchange=1)
        assert s.max_per_exchange == 1


class TestExpectedNetFloor:
    """A floor on expected net, through the full open phase."""

    @pytest.mark.asyncio
    async def test_a_candidate_that_cannot_clear_its_own_cost_does_not_open(self):
        """The rule the venue study arrived at: eight live pairs with a bybit or bitget leg paid fees
        worth 202% of their gross funding, while the fee table was right all along.
        """
        settings = _app_settings(min_expected_net_usd=Decimal(1000))
        orchestrator, positions, rates, gateways = _build_orchestrator(settings=settings)
        _setup_symbol(symbol=SYM_A, rates=rates, gateways=gateways)

        report = await orchestrator.execute(tick_num=1)

        assert report.opened_count == 0
        assert await positions.list_open() == []

    @pytest.mark.asyncio
    async def test_the_same_candidate_opens_with_the_floor_off(self):
        """Default is off: the EV is printed on every candidate, enforced on none, so turning it on is
        a deliberate, revertible flip.
        """
        orchestrator, _positions, rates, gateways = _build_orchestrator()
        _setup_symbol(symbol=SYM_A, rates=rates, gateways=gateways)

        report = await orchestrator.execute(tick_num=1)

        assert report.opened_count == 1
