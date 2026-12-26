"""End-to-end integration test: TradingBot._tick with fake ports."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bot.application.services.stop_signal import StopSignal
from bot.application.services.tick_orchestrator import TickOrchestrator
from bot.application.use_cases.accrue_funding import AccrueFundingUseCase
from bot.application.use_cases.close_position import ClosePositionUseCase
from bot.application.use_cases.evaluate_exits import EvaluateExitsUseCase
from bot.application.use_cases.open_position import OpenPositionUseCase
from bot.application.use_cases.scan_opportunities import ScanOpportunitiesUseCase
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
from bot.domain.value_objects.money import Money, Price, Quantity
from bot.domain.value_objects.percentages import AnnualRate, Ratio, SlippagePct
from bot.domain.value_objects.side import Side
from bot.domain.value_objects.symbol import (
    Exchange,
    ExchangeKind,
    ExchangePair,
    Symbol,
)
from bot.infrastructure.config.loader import AppSettings
from bot.infrastructure.funding.dry_run_funding_simulator import DryRunFundingSimulator
from bot.infrastructure.funding.null_funding_simulator import NullFundingSimulator
from bot.infrastructure.market_data.null_symbols_filters import NullSymbolFiltersProvider
from bot.infrastructure.market_data.null_tradability_checker import NullTradabilityChecker
from bot.infrastructure.volatility.null_volatility_checker import NullVolatilityChecker
from bot.presentation.bot import TradingBot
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


ANCHOR = datetime(2026, 4, 16, 12, 0, tzinfo=UTC)  # noon UTC - aligns with 1h/4h/8h settlements
ASTER = Exchange("aster")
BINANCE = Exchange("binance")
BTC = Symbol("BTCUSDT")

# Force hourly settlements on both legs for predictable test arithmetic.
HOURLY_INTERVALS = {
    f"{BTC}:{ASTER}": 1,
    f"{BTC}:{BINANCE}": 1,
}


class _FakeIntervalProvider:
    """Minimal FundingIntervalProvider double for rate-repo tests."""

    def __init__(self, overrides: dict[str, int] | None = None) -> None:
        self._overrides = overrides or {}

    async def get(self, symbol: Symbol, exchange: Exchange) -> int:
        return self._overrides.get(f"{symbol}:{exchange}", 8)

    def get_cached_or_none(self, symbol: Symbol, exchange: Exchange) -> int | None:
        key = f"{symbol}:{exchange}"
        if key in self._overrides:
            return self._overrides[key]
        return None  # cold cache - repo will use its own fallback


# Helpers


def _pair() -> ExchangePair:
    return ExchangePair(
        long_exchange=ASTER,
        short_exchange=BINANCE,
        dex_side=ExchangeKind.DEX,
    )


def _app_settings(**overrides) -> AppSettings:
    from bot.infrastructure.config.loader import DatabaseSettings, DataSettings, TelegramSettings

    defaults = {
        "dry_run": True,
        "max_positions": 4,
        "max_per_exchange": 3,
        "cooldown_same_symbol_sec": 3600,
        "position_size_usd": Decimal(600),
        "leverage": Decimal(1),
        "scan_interval_sec": 300,
        "monitor_interval_sec": 60,
        "trading_dex": (ASTER,),
        "trading_cex": (BINANCE,),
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


def _add_set_funding_method(fake_gw: FakeExchangeGateway) -> None:

    def set_simulated_funding(symbol: Symbol, amount: Money) -> None:
        fake_gw.funding_payments[symbol] = amount

    fake_gw.set_simulated_funding = set_simulated_funding  # type: ignore[attr-defined]


def _make_open_position(
    *,
    symbol: Symbol,
    opened_at: datetime,
    long_price_str: str,
    short_price_str: str,
    quantity_str: str,
) -> Position:
    pair = _pair()
    pos = Position.new(symbol=symbol, pair=pair)
    qty = Quantity(Decimal(quantity_str))
    pos.open(
        long_fill=LegFill(
            exchange=pair.long_exchange.name,
            side=Side.LONG,
            quantity=qty,
            price=Price(Decimal(long_price_str)),
        ),
        short_fill=LegFill(
            exchange=pair.short_exchange.name,
            side=Side.SHORT,
            quantity=-qty,
            price=Price(Decimal(short_price_str)),
        ),
        entry_slippage=SlippagePct.from_percent("0.01"),
        occurred_at=opened_at,
    )
    pos.pull_events()
    return pos


def _build_bot(
    *,
    settings: AppSettings,
    positions: FakePositionRepository,
    trades: FakeTradeRepository,
    rates: FakeRateRepository,
    gateways: dict[Exchange, FakeExchangeGateway],
    ledger: FakeFundingLedger,
    watermarks: FakeWatermarkStore,
    notifier: FakeNotifier,
    event_bus: FakeEventBus,
    clock: FakeClock,
    use_dry_run_simulator: bool,
    interval_overrides: dict[str, int] | None = None,
) -> TradingBot:
    uow_factory = make_uow_factory(positions, trades)
    fees = FakeFeeProvider()
    liquidity = FakeLiquidityChecker()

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
            min_score=Ratio(Decimal("0.3")),
            min_liquidity=Ratio(Decimal("0.5")),
            live_basis_slippage_tolerance=SlippagePct.from_percent("0.5"),
        ),
        fee_provider=fees,
        positions=positions,
        max_positions=10,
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

    funding_simulator = (
        DryRunFundingSimulator(
            positions=positions,
            rates=rates,
            gateways=dict(gateways),
            clock=clock,
        )
        if use_dry_run_simulator
        else NullFundingSimulator()
    )

    orchestrator = TickOrchestrator(
        settings=settings,
        scan_uc=scan_uc,
        open_uc=open_uc,
        close_uc=close_uc,
        evaluate_uc=evaluate_uc,
        accrue_uc=accrue_uc,
        positions=positions,
        funding_simulator=funding_simulator,
        sizer=PositionSizer(),
    )

    bot = TradingBot(
        settings=settings,
        orchestrator=orchestrator,
        positions=positions,
        notifier=notifier,
    )

    return bot, orchestrator


def _setup_standard_market(
    *,
    rates: FakeRateRepository,
    gateways: dict[Exchange, FakeExchangeGateway],
    anchor: datetime,
) -> None:
    """Canonical rate/quote setup used across tests."""
    rates.series[(BTC, ASTER)] = rate_series_constant(
        symbol=BTC,
        exchange=ASTER,
        hourly_rate_str="0.00002",
        anchor=anchor,
    )
    rates.series[(BTC, BINANCE)] = rate_series_constant(
        symbol=BTC,
        exchange=BINANCE,
        hourly_rate_str="0.0001",
        anchor=anchor,
    )
    gateways[ASTER].quotes[BTC] = quote(
        symbol=BTC,
        exchange=ASTER,
        mid_price="60000",
        anchor=anchor,
    )
    gateways[BINANCE].quotes[BTC] = quote(
        symbol=BTC,
        exchange=BINANCE,
        mid_price="60010",
        anchor=anchor,
    )


# Tests


@pytest.mark.asyncio
async def test_dry_run_tick_accrues_funding_across_settlements():
    """Given: position held long enough to cross at least one hourly settlement
           on each leg
    When:  _tick() runs
    Then:  position.funding_received > 0
    """
    positions = FakePositionRepository()
    trades = FakeTradeRepository()
    rates = FakeRateRepository()
    gateways = {
        ASTER: FakeExchangeGateway(exchange_name=ASTER),
        BINANCE: FakeExchangeGateway(exchange_name=BINANCE),
    }
    for gw in gateways.values():
        _add_set_funding_method(gw)

    # 5h hold - crosses 5 hourly settlements (ANCHOR-4h, -3h, -2h, -1h, ANCHOR)
    opened_at = ANCHOR - timedelta(hours=5)
    pos = _make_open_position(
        symbol=BTC,
        opened_at=opened_at,
        long_price_str="60000",
        short_price_str="60010",
        quantity_str="0.01",
    )
    await positions.save(pos)

    _setup_standard_market(rates=rates, gateways=gateways, anchor=ANCHOR)

    clock = FakeClock(current=ANCHOR)
    _bot, orchestrator = _build_bot(
        settings=_app_settings(),
        positions=positions,
        trades=trades,
        rates=rates,
        gateways=gateways,
        ledger=FakeFundingLedger(),
        watermarks=FakeWatermarkStore(),
        notifier=FakeNotifier(),
        event_bus=FakeEventBus(),
        clock=clock,
        use_dry_run_simulator=True,
        interval_overrides=HOURLY_INTERVALS,
    )

    await orchestrator.execute(1)

    fresh = await positions.get(pos.id)
    assert fresh is not None
    assert fresh.funding_received.amount > Decimal(0), (
        f"Expected positive funding after 5 settlements; got {fresh.funding_received.amount}"
    )


@pytest.mark.asyncio
async def test_dry_run_no_accrual_between_settlements():
    """Settlement at 12:00 UTC, hold 12:00-12:30."""
    positions = FakePositionRepository()
    trades = FakeTradeRepository()
    rates = FakeRateRepository()
    gateways = {
        ASTER: FakeExchangeGateway(exchange_name=ASTER),
        BINANCE: FakeExchangeGateway(exchange_name=BINANCE),
    }
    for gw in gateways.values():
        _add_set_funding_method(gw)

    # Opened exactly at settlement boundary, 30 minutes before next one
    opened_at = ANCHOR  # 12:00 UTC
    pos = _make_open_position(
        symbol=BTC,
        opened_at=opened_at,
        long_price_str="60000",
        short_price_str="60010",
        quantity_str="0.01",
    )
    await positions.save(pos)

    now = ANCHOR + timedelta(minutes=30)
    _setup_standard_market(rates=rates, gateways=gateways, anchor=now)

    clock = FakeClock(current=now)
    _bot, orchestrator = _build_bot(
        settings=_app_settings(),
        positions=positions,
        trades=trades,
        rates=rates,
        gateways=gateways,
        ledger=FakeFundingLedger(),
        watermarks=FakeWatermarkStore(),
        notifier=FakeNotifier(),
        event_bus=FakeEventBus(),
        clock=clock,
        use_dry_run_simulator=True,
        interval_overrides=HOURLY_INTERVALS,
    )

    await orchestrator.execute(1)

    fresh = await positions.get(pos.id)
    assert fresh is not None
    assert fresh.funding_received.amount == Decimal(0), (
        f"Expected zero funding before first settlement; got {fresh.funding_received.amount}"
    )


@pytest.mark.asyncio
async def test_dry_run_funding_grows_on_each_settlement():
    """Each time clock advances past another hourly settlement, cumulative funding on the position
    should step up by one settlement's payment.
    """
    positions = FakePositionRepository()
    trades = FakeTradeRepository()
    rates = FakeRateRepository()
    gateways = {
        ASTER: FakeExchangeGateway(exchange_name=ASTER),
        BINANCE: FakeExchangeGateway(exchange_name=BINANCE),
    }
    for gw in gateways.values():
        _add_set_funding_method(gw)

    opened_at = ANCHOR - timedelta(hours=1)  # 11:00 UTC
    pos = _make_open_position(
        symbol=BTC,
        opened_at=opened_at,
        long_price_str="60000",
        short_price_str="60010",
        quantity_str="0.01",
    )
    await positions.save(pos)

    _setup_standard_market(rates=rates, gateways=gateways, anchor=ANCHOR)

    clock = FakeClock(current=ANCHOR)  # 12:00 UTC -> 1 settlement in window
    _bot, orchestrator = _build_bot(
        settings=_app_settings(),
        positions=positions,
        trades=trades,
        rates=rates,
        gateways=gateways,
        ledger=FakeFundingLedger(),
        watermarks=FakeWatermarkStore(),
        notifier=FakeNotifier(),
        event_bus=FakeEventBus(),
        clock=clock,
        use_dry_run_simulator=True,
        interval_overrides=HOURLY_INTERVALS,
    )

    await orchestrator.execute(1)
    p1 = (await positions.get(pos.id)).funding_received.amount  # type: ignore[union-attr]

    # Advance 5h -> 5 more settlements crossed (13, 14, 15, 16, 17 UTC)
    clock.current = ANCHOR + timedelta(hours=5)
    rates.series[(BTC, ASTER)] = rate_series_constant(
        symbol=BTC,
        exchange=ASTER,
        hourly_rate_str="0.00002",
        anchor=clock.current,
    )
    rates.series[(BTC, BINANCE)] = rate_series_constant(
        symbol=BTC,
        exchange=BINANCE,
        hourly_rate_str="0.0001",
        anchor=clock.current,
    )

    await orchestrator.execute(2)
    p2 = (await positions.get(pos.id)).funding_received.amount  # type: ignore[union-attr]

    assert p2 > p1, f"Funding should grow after crossing settlements: t1={p1}, t2={p2}"
    # Roughly 6x growth (1 -> 6 settlements), allow slack for rate basis
    # asymmetry.
    assert p2 > p1 * Decimal("4"), f"Expected ~6x growth, got {p2 / p1:.2f}x"


@pytest.mark.asyncio
async def test_live_mode_tick_does_not_simulate_funding():
    """In live mode NullFundingSimulator is a no-op."""
    positions = FakePositionRepository()
    trades = FakeTradeRepository()
    rates = FakeRateRepository()
    gateways = {
        ASTER: FakeExchangeGateway(exchange_name=ASTER),
        BINANCE: FakeExchangeGateway(exchange_name=BINANCE),
    }

    opened_at = ANCHOR - timedelta(hours=5)
    pos = _make_open_position(
        symbol=BTC,
        opened_at=opened_at,
        long_price_str="60000",
        short_price_str="60010",
        quantity_str="0.01",
    )
    await positions.save(pos)

    _setup_standard_market(rates=rates, gateways=gateways, anchor=ANCHOR)

    clock = FakeClock(current=ANCHOR)
    _bot, orchestrator = _build_bot(
        settings=_app_settings(dry_run=False),
        positions=positions,
        trades=trades,
        rates=rates,
        gateways=gateways,
        ledger=FakeFundingLedger(),
        watermarks=FakeWatermarkStore(),
        notifier=FakeNotifier(),
        event_bus=FakeEventBus(),
        clock=clock,
        use_dry_run_simulator=False,
    )

    await orchestrator.execute(1)

    fresh = await positions.get(pos.id)
    assert fresh is not None
    assert fresh.funding_received.amount == Decimal(0)


@pytest.mark.asyncio
async def test_phase_timeout_reaches_heartbeat_recorder():
    """A TickError with is_timeout=True must hit the on_phase_timeout hook."""
    from bot.application.services.tick_orchestrator import TickError, TickPhase, TickReport

    recorded: list[str] = []
    bot = TradingBot(
        settings=_app_settings(),
        orchestrator=SimpleNamespace(stop=StopSignal()),  # _handle_report never ticks it
        positions=FakePositionRepository(),
        notifier=FakeNotifier(),
        on_phase_timeout=recorded.append,
    )

    report = TickReport(
        tick=7,
        errors=[
            TickError(TickPhase.SCAN, "timeout after 300s", is_timeout=True),
            TickError(TickPhase.OPEN, "boom", is_timeout=False),  # non-timeout: not recorded
        ],
    )
    await bot._handle_report(report)

    assert recorded == ["scan"]


@pytest.mark.asyncio
async def test_phase_timeout_hook_optional():
    """Default wiring (no hook) must keep working - hook is opt-in."""
    from bot.application.services.tick_orchestrator import TickError, TickPhase, TickReport

    bot = TradingBot(
        settings=_app_settings(),
        orchestrator=SimpleNamespace(stop=StopSignal()),
        positions=FakePositionRepository(),
        notifier=FakeNotifier(),
    )
    report = TickReport(tick=1, errors=[TickError(TickPhase.SCAN, "timeout after 300s", is_timeout=True)])
    await bot._handle_report(report)  # must not raise
