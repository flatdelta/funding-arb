"""Tests for cooldown_same_symbol_sec and phase ordering in TickOrchestrator."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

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
SYM_A = Symbol("AUSDT")
SYM_B = Symbol("BUSDT")


# Helpers


def _pair() -> ExchangePair:
    return ExchangePair(
        long_exchange=ASTER,
        short_exchange=BINANCE,
        dex_side=ExchangeKind.DEX,
    )


def _app_settings(*, cooldown_sec: int = 3600, max_positions: int = 10, **overrides):
    from bot.application.settings import AppSettings, DatabaseSettings, DataSettings, TelegramSettings

    defaults = {
        "dry_run": True,
        "max_positions": max_positions,
        "max_per_exchange": 10,
        "cooldown_same_symbol_sec": cooldown_sec,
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


def _make_open_position(
    symbol: Symbol,
    opened_at: datetime = ANCHOR - timedelta(hours=2),
) -> Position:
    pair = _pair()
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
    symbol: Symbol,
    rates: FakeRateRepository,
    gateways: dict[Exchange, FakeExchangeGateway],
) -> None:
    for exch in (ASTER, BINANCE):
        rates.series[(symbol, exch)] = rate_series_constant(
            symbol=symbol,
            exchange=exch,
            hourly_rate_str="0.0001" if exch == BINANCE else "0.00002",
            anchor=ANCHOR,
        )
        gateways[exch].quotes[symbol] = quote(
            symbol=symbol,
            exchange=exch,
            mid_price="60000",
            anchor=ANCHOR,
        )


def _build_orchestrator(*, cooldown_sec: int = 3600, max_positions: int = 10, min_entry_score=None):
    settings = _app_settings(cooldown_sec=cooldown_sec, max_positions=max_positions)
    if min_entry_score is not None:
        settings = replace(settings, min_entry_score=min_entry_score)
    positions = FakePositionRepository()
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
    )

    return orchestrator, positions, rates, gateways


# Cooldown tests


class TestCooldown:
    """cooldown_same_symbol_sec blocks re-entry after exit."""

    @pytest.mark.asyncio
    async def test_cooldown_blocks_immediate_reentry(self):
        """After recording a cooldown for SYM_A, the orchestrator should skip SYM_A in _phase_open even
        though it's in scan results.
        """
        orch, _positions, rates, gateways = _build_orchestrator(cooldown_sec=3600)

        # Manually set a cooldown as if SYM_A was just closed
        orch._cooldowns[str(SYM_A)] = ANCHOR + timedelta(hours=1)

        _setup_symbol(SYM_A, rates, gateways)

        # Patch _clock_now to return ANCHOR (before cooldown expires)
        with patch.object(orch, "_clock_now", return_value=ANCHOR):
            report = await orch.execute(tick_num=1)

        assert report.opened_count == 0

    @pytest.mark.asyncio
    async def test_cooldown_expires(self):
        """After cooldown expires, the symbol should be openable again."""
        orch, _positions, rates, gateways = _build_orchestrator(cooldown_sec=3600)

        # Set cooldown that expired 1 minute ago
        orch._cooldowns[str(SYM_A)] = ANCHOR - timedelta(minutes=1)

        _setup_symbol(SYM_A, rates, gateways)

        with patch.object(orch, "_clock_now", return_value=ANCHOR):
            report = await orch.execute(tick_num=1)

        assert report.opened_count == 1

    @pytest.mark.asyncio
    async def test_cooldown_zero_disables(self):
        """cooldown_same_symbol_sec=0 should never block."""
        orch, _positions, rates, gateways = _build_orchestrator(cooldown_sec=0)

        # _record_cooldown with cd_sec=0 should not add entry
        from bot.domain.value_objects.symbol import Symbol

        orch._record_cooldown(Symbol("XUSDT"), ANCHOR)
        assert "XUSDT" not in orch._cooldowns

        _setup_symbol(SYM_A, rates, gateways)

        with patch.object(orch, "_clock_now", return_value=ANCHOR):
            report = await orch.execute(tick_num=1)

        assert report.opened_count == 1

    @pytest.mark.asyncio
    async def test_cooldown_does_not_block_other_symbols(self):
        """Cooldown on SYM_A should not prevent opening SYM_B."""
        orch, _positions, rates, gateways = _build_orchestrator(cooldown_sec=3600)

        orch._cooldowns[str(SYM_A)] = ANCHOR + timedelta(hours=1)

        _setup_symbol(SYM_A, rates, gateways)
        _setup_symbol(SYM_B, rates, gateways)

        with patch.object(orch, "_clock_now", return_value=ANCHOR):
            report = await orch.execute(tick_num=1)

        # SYM_A blocked by cooldown, SYM_B should open
        assert report.opened_count == 1
        opened_syms = {o.symbol for o in report.opened}
        assert SYM_A not in opened_syms
        assert SYM_B in opened_syms

    def test_record_cooldown_normal_exit(self):
        """Normal exit records configurable cooldown."""
        orch, *_ = _build_orchestrator(cooldown_sec=7200)
        orch._record_cooldown(SYM_A, ANCHOR)
        assert str(SYM_A) in orch._cooldowns
        expected = ANCHOR + timedelta(seconds=7200)
        assert orch._cooldowns[str(SYM_A)] == expected

    def test_record_cooldown_liquidation_uses_4h(self):
        """Liquidation always uses 4h cooldown regardless of config."""
        orch, *_ = _build_orchestrator(cooldown_sec=60)  # 1 min normal cooldown
        orch._record_cooldown(SYM_A, ANCHOR, liquidation=True)
        expected = ANCHOR + timedelta(hours=4)
        assert orch._cooldowns[str(SYM_A)] == expected


# Phase ordering tests


class TestPhaseOrdering:
    """Exits must run before opens so freed slots are reused same tick."""

    @pytest.mark.asyncio
    async def test_phases_run_in_correct_order(self):
        """Verify that evaluate+close runs before scan+open by tracking call order on the
        orchestrator's internal methods.
        """
        orch, _positions, rates, gateways = _build_orchestrator()

        call_order: list[str] = []

        orig_simulate = orch._phase_simulate
        orig_accrue = orch._phase_accrue
        orig_liq = orch._phase_liquidation_check
        orig_eval = orch._phase_evaluate_and_close
        orig_scan = orch._phase_scan
        orig_open = orch._phase_open

        async def track_simulate(r):
            call_order.append("simulate")
            return await orig_simulate(r)

        async def track_accrue(r):
            call_order.append("accrue")
            return await orig_accrue(r)

        async def track_liq(r, now):
            call_order.append("liquidation")
            return await orig_liq(r, now)

        async def track_eval(r, now):
            call_order.append("evaluate")
            return await orig_eval(r, now)

        async def track_scan(r):
            call_order.append("scan")
            return await orig_scan(r)

        async def track_open(r, sr, now):
            call_order.append("open")
            return await orig_open(r, sr, now)

        orch._phase_simulate = track_simulate
        orch._phase_accrue = track_accrue
        orch._phase_liquidation_check = track_liq
        orch._phase_evaluate_and_close = track_eval
        orch._phase_scan = track_scan
        orch._phase_open = track_open

        _setup_symbol(SYM_A, rates, gateways)

        with patch.object(orch, "_clock_now", return_value=ANCHOR):
            await orch.execute(tick_num=1)

        # Exits (evaluate) must come before scan and open
        assert call_order.index("simulate") < call_order.index("scan")
        assert call_order.index("accrue") < call_order.index("scan")
        assert call_order.index("evaluate") < call_order.index("scan")
        assert call_order.index("scan") < call_order.index("open")


class TestAppSettingsCooldownValidation:
    def test_rejects_negative_cooldown(self):
        with pytest.raises(ValueError, match="cooldown_same_symbol_sec"):
            _app_settings(cooldown_sec=-1)

    def test_accepts_zero_cooldown(self):
        s = _app_settings(cooldown_sec=0)
        assert s.cooldown_same_symbol_sec == 0

    def test_accepts_positive_cooldown(self):
        s = _app_settings(cooldown_sec=3600)
        assert s.cooldown_same_symbol_sec == 3600


class TestMinEntryScoreAtRank:
    """A candidate under the entry floor is skipped at RANK, not offered."""

    @pytest.mark.asyncio
    async def test_candidate_below_floor_never_reaches_the_open_path(self):
        # Floor above anything the scan can produce -> nothing may open.
        orch, _positions, rates, gateways = _build_orchestrator(min_entry_score=Decimal("0.99"))
        _setup_symbol(SYM_A, rates, gateways)

        with patch.object(orch, "_clock_now", return_value=ANCHOR):
            report = await orch.execute(tick_num=1)
        assert report.opened_count == 0

    @pytest.mark.asyncio
    async def test_candidate_above_floor_still_opens(self):
        orch, _positions, rates, gateways = _build_orchestrator(min_entry_score=Decimal("0"))
        _setup_symbol(SYM_A, rates, gateways)

        with patch.object(orch, "_clock_now", return_value=ANCHOR):
            report = await orch.execute(tick_num=1)
        assert report.opened_count == 1


class TestVenueRefusalCooldown:
    """A candidate the VENUE refused must not be retried at tick cadence."""

    @pytest.mark.asyncio
    async def test_a_cooling_candidate_never_reaches_the_open_path(self):
        orch, _positions, rates, gateways = _build_orchestrator(min_entry_score=Decimal("0"))
        _setup_symbol(SYM_A, rates, gateways)
        orch._note_leg_rejection((SYM_A.value, ASTER.name, BINANCE.name), ANCHOR)

        with patch.object(orch, "_clock_now", return_value=ANCHOR):
            report = await orch.execute(tick_num=1)
        assert report.opened_count == 0

    @pytest.mark.asyncio
    async def test_it_opens_again_once_the_cooldown_has_run_out(self):
        orch, _positions, rates, gateways = _build_orchestrator(min_entry_score=Decimal("0"))
        _setup_symbol(SYM_A, rates, gateways)
        orch._note_leg_rejection((SYM_A.value, ASTER.name, BINANCE.name), ANCHOR)

        later = ANCHOR + timedelta(seconds=orch._LEG_REJECT_BACKOFF_SEC[0] + 1)
        with patch.object(orch, "_clock_now", return_value=later):
            report = await orch.execute(tick_num=2)
        assert report.opened_count == 1

    def test_venue_keyed_rejection_cools_every_pair_with_that_leg(self):
        orch, _positions, _rates, _gateways = _build_orchestrator(min_entry_score=Decimal("0"))
        orch._note_leg_rejection(
            (SYM_A.value, ASTER.name, BINANCE.name),
            ANCHOR,
            failed_exchanges=(BINANCE.name,),
        )
        assert orch._leg_rejection_cooling((SYM_A.value, "bitget", BINANCE.name), ANCHOR)
        # The failing venue on the OTHER side of a pair also cools.
        assert orch._leg_rejection_cooling((SYM_A.value, BINANCE.name, "bitget"), ANCHOR)
        # A pair not carrying the failing venue is unaffected.
        assert not orch._leg_rejection_cooling((SYM_A.value, ASTER.name, "bitget"), ANCHOR)

    def test_venue_keyed_backoff_escalates_across_pairs(self):
        """Rejections of the same (symbol, venue) escalate the backoff even when each attempt came from
        a different pair - the three free hyperliquid ACEUSDT long refusals (16-17.08) should have
        carried 24h of cooldown into the 18.08 short attempt.
        """
        orch, _positions, _rates, _gateways = _build_orchestrator(min_entry_score=Decimal("0"))
        key_venue = (SYM_A.value, BINANCE.name)
        orch._note_leg_rejection((SYM_A.value, ASTER.name, BINANCE.name), ANCHOR, failed_exchanges=(BINANCE.name,))
        orch._note_leg_rejection((SYM_A.value, "bitget", BINANCE.name), ANCHOR, failed_exchanges=(BINANCE.name,))
        orch._note_leg_rejection((SYM_A.value, "gate", BINANCE.name), ANCHOR, failed_exchanges=(BINANCE.name,))
        assert orch._leg_venue_rejected_count[key_venue] == 3
        expected_until = ANCHOR + timedelta(seconds=orch._LEG_REJECT_BACKOFF_SEC[2])
        assert orch._leg_venue_rejected_until[key_venue] == expected_until

    def test_successful_open_clears_venue_keys_for_both_legs(self):
        orch, _positions, _rates, _gateways = _build_orchestrator(min_entry_score=Decimal("0"))
        orch._note_leg_rejection((SYM_A.value, ASTER.name, BINANCE.name), ANCHOR, failed_exchanges=(BINANCE.name,))
        assert orch._leg_rejection_cooling((SYM_A.value, ASTER.name, BINANCE.name), ANCHOR)
        orch._clear_leg_rejections((SYM_A.value, ASTER.name, BINANCE.name))
        assert not orch._leg_rejection_cooling((SYM_A.value, ASTER.name, BINANCE.name), ANCHOR)
        assert (SYM_A.value, BINANCE.name) not in orch._leg_venue_rejected_count
