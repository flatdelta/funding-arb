"""Verify that the DI container can resolve every use case and its full dependency tree without errors."""

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from dishka import AsyncContainer

from bot.application.use_cases.accrue_funding import AccrueFundingUseCase
from bot.application.use_cases.close_position import ClosePositionUseCase
from bot.application.use_cases.evaluate_exits import EvaluateExitsUseCase
from bot.application.use_cases.open_position import OpenPositionUseCase
from bot.application.use_cases.scan_opportunities import ScanOpportunitiesUseCase
from bot.di.container import make_container
from bot.di.types import GatewayRegistry, UowFactory
from bot.domain.services.composite_scorer import CompositeScorer
from bot.domain.services.config import ExitConfig, FilterConfig, ScoringConfig
from bot.domain.services.entry_validator import EntryValidator
from bot.domain.services.exit_policy import ExitPolicy
from bot.domain.services.opportunity_filter import OpportunityFilter
from bot.domain.services.rate_persistence import RatePersistenceService
from bot.infrastructure.config.loader import AppSettings


TEST_CONFIG = {
    "trading_dex": ["aster", "lighter"],
    "trading_cex": ["okx", "binance"],
    "allow_dex_cex": True,
    "allow_cex_cex": False,
    "allow_dex_dex": False,
    "max_positions": 4,
    "max_per_exchange": 3,
    "position_size_usd": 600,
    "leverage": 3.0,
    "scan_interval_sec": 300,
    "monitor_interval_sec": 60,
    "dry_run": True,
    "w_persistence": 0.3364,
    "w_breakeven": 0.3084,
    "w_magnitude": 0.2523,
    "w_entry_penalty": 0.1028,
    "w_streak": 0.0,
    "breakeven_max_hours": 38.87,
    "min_rate_history_hours": 48,
    "min_avg_spread_3d_apr": 125,
    "min_rate_stability_3d": 0.55,
    "max_entry_spread_pct": -0.5,
    "min_hold_apr_24h": 56.94,
    "inversion_grace_hours": 12,
    "opp_cost_ratio": 2.21,
    "max_hold_days": 30,
    "bleeding_min_hold_hours": 14,
    "rolling_funding_hours": 24,
    "hard_stop_loss_pct": 0,
    "dex_maker_fees": {"aster": 0.0001, "lighter": 0.0},
    "dex_taker_fees": {"aster": 0.00045, "lighter": 0.0},
    "cex_taker_fees": {"okx": 0.0005, "binance": 0.0004},
    "state_db_url": "postgresql+psycopg://stub:stub@localhost:5432/stub",  # pragma: allowlist secret
    "log_file": "logs/test.log",
}


@pytest_asyncio.fixture
async def container():
    c = make_container(TEST_CONFIG)
    yield c
    await c.close()


# Config resolution


class TestConfigResolution:
    @pytest.mark.asyncio
    async def test_scoring_config(self, container: AsyncContainer):
        cfg = await container.get(ScoringConfig)
        assert cfg.weights.w_persistence.fraction > 0

    @pytest.mark.asyncio
    async def test_filter_config(self, container: AsyncContainer):
        cfg = await container.get(FilterConfig)
        assert cfg.min_rate_history_hours > 0

    @pytest.mark.asyncio
    async def test_exit_config(self, container: AsyncContainer):
        cfg = await container.get(ExitConfig)
        assert cfg.max_hold_days > 0

    @pytest.mark.asyncio
    async def test_app_settings(self, container: AsyncContainer):
        settings = await container.get(AppSettings)
        assert settings.dry_run is True
        assert settings.max_positions == 4
        assert len(settings.trading_dex) == 2
        assert len(settings.trading_cex) == 2


# Domain services resolution


class TestDomainServicesResolution:
    @pytest.mark.asyncio
    async def test_rate_persistence_service(self, container: AsyncContainer):
        svc = await container.get(RatePersistenceService)
        assert isinstance(svc, RatePersistenceService)

    @pytest.mark.asyncio
    async def test_composite_scorer(self, container: AsyncContainer):
        scorer = await container.get(CompositeScorer)
        assert isinstance(scorer, CompositeScorer)

    @pytest.mark.asyncio
    async def test_opportunity_filter(self, container: AsyncContainer):
        f = await container.get(OpportunityFilter)
        assert isinstance(f, OpportunityFilter)

    @pytest.mark.asyncio
    async def test_exit_policy(self, container: AsyncContainer):
        p = await container.get(ExitPolicy)
        assert isinstance(p, ExitPolicy)

    @pytest.mark.asyncio
    async def test_entry_validator(self, container: AsyncContainer):
        v = await container.get(EntryValidator)
        assert isinstance(v, EntryValidator)


# Infrastructure resolution


class TestInfraResolution:
    @pytest.mark.asyncio
    async def test_gateway_registry(self, container: AsyncContainer):
        registry = await container.get(GatewayRegistry)
        from bot.domain.value_objects.symbol import Exchange

        # 4 exchanges configured: aster, lighter, okx, binance
        assert len(registry) == 4
        assert Exchange("aster") in registry
        assert Exchange("binance") in registry

    @pytest.mark.asyncio
    async def test_uow_factory_callable(self, container: AsyncContainer):
        factory = await container.get(UowFactory)
        assert callable(factory)

    @pytest.mark.asyncio
    async def test_uow_factory_creates_uow(self, container: AsyncContainer):
        factory = await container.get(UowFactory)
        uow = factory()
        from bot.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork

        assert isinstance(uow, SqlAlchemyUnitOfWork)


# Use case resolution - the critical tests


class TestUseCaseResolution:
    """Each test resolves one use case."""

    @pytest.mark.asyncio
    async def test_scan_opportunities(self, container: AsyncContainer):
        uc = await container.get(ScanOpportunitiesUseCase)
        assert isinstance(uc, ScanOpportunitiesUseCase)

    @pytest.mark.asyncio
    async def test_open_position(self, container: AsyncContainer):
        uc = await container.get(OpenPositionUseCase)
        assert isinstance(uc, OpenPositionUseCase)

    @pytest.mark.asyncio
    async def test_close_position(self, container: AsyncContainer):
        uc = await container.get(ClosePositionUseCase)
        assert isinstance(uc, ClosePositionUseCase)

    @pytest.mark.asyncio
    async def test_evaluate_exits(self, container: AsyncContainer):
        uc = await container.get(EvaluateExitsUseCase)
        assert isinstance(uc, EvaluateExitsUseCase)

    @pytest.mark.asyncio
    async def test_accrue_funding(self, container: AsyncContainer):
        uc = await container.get(AccrueFundingUseCase)
        assert isinstance(uc, AccrueFundingUseCase)


# Singleton guarantee


class TestSingletons:
    """APP-scoped objects must be the same instance on repeated gets."""

    @pytest.mark.asyncio
    async def test_scorer_is_singleton(self, container: AsyncContainer):
        a = await container.get(CompositeScorer)
        b = await container.get(CompositeScorer)
        assert a is b

    @pytest.mark.asyncio
    async def test_scan_uc_is_singleton(self, container: AsyncContainer):
        a = await container.get(ScanOpportunitiesUseCase)
        b = await container.get(ScanOpportunitiesUseCase)
        assert a is b


class TestHlOiCapWiring:
    """The guard wraps tradability only when hyperliquid is actually traded - every other configuration
    keeps the bare checker and pays nothing.
    """

    async def test_hl_in_the_venue_set_wraps_the_checker(self):
        from bot.application.ports.tradability_checker import TradabilityChecker
        from bot.infrastructure.exchanges.hyperliquid.oi_cap import HyperliquidOiCapGuard

        cfg = dict(TEST_CONFIG)
        cfg["trading_dex"] = ["aster", "hyperliquid"]
        c = make_container(cfg)
        try:
            checker = await c.get(TradabilityChecker)
            assert isinstance(checker, HyperliquidOiCapGuard)
        finally:
            await c.close()

    async def test_without_hl_the_bare_checker_survives(self):
        from bot.application.ports.tradability_checker import TradabilityChecker
        from bot.infrastructure.exchanges.hyperliquid.oi_cap import HyperliquidOiCapGuard

        c = make_container(TEST_CONFIG)
        try:
            checker = await c.get(TradabilityChecker)
            assert not isinstance(checker, HyperliquidOiCapGuard)
        finally:
            await c.close()


class TestPhemexOiCapWiring:
    async def test_phemex_in_the_venue_set_wraps_the_checker(self):
        from bot.application.ports.tradability_checker import TradabilityChecker
        from bot.infrastructure.exchanges.phemex.oi_cap import PhemexOiCapGuard

        cfg = dict(TEST_CONFIG)
        cfg["trading_cex"] = ["binance", "phemex"]
        c = make_container(cfg)
        try:
            checker = await c.get(TradabilityChecker)
            assert isinstance(checker, PhemexOiCapGuard)
        finally:
            await c.close()

    async def test_both_guards_stack(self):
        """Order matters only in that each must still see its own venue; the phemex guard delegates
        hyperliquid symbols down the chain.
        """
        from bot.application.ports.tradability_checker import TradabilityChecker
        from bot.infrastructure.exchanges.hyperliquid.oi_cap import HyperliquidOiCapGuard
        from bot.infrastructure.exchanges.phemex.oi_cap import PhemexOiCapGuard

        cfg = dict(TEST_CONFIG)
        cfg["trading_dex"] = ["aster", "hyperliquid"]
        cfg["trading_cex"] = ["binance", "phemex"]
        c = make_container(cfg)
        try:
            checker = await c.get(TradabilityChecker)
            assert isinstance(checker, PhemexOiCapGuard)
            assert isinstance(checker._base, HyperliquidOiCapGuard)
        finally:
            await c.close()

    async def test_without_phemex_the_bare_checker_survives(self):
        from bot.application.ports.tradability_checker import TradabilityChecker
        from bot.infrastructure.exchanges.phemex.oi_cap import PhemexOiCapGuard

        c = make_container(TEST_CONFIG)
        try:
            checker = await c.get(TradabilityChecker)
            assert not isinstance(checker, PhemexOiCapGuard)
        finally:
            await c.close()


class TestEntryRejectionRecorderWiring:
    @pytest.mark.asyncio
    async def test_recorder_resolves_to_the_standalone_implementation(self, container):
        # The refusal journal is wired app-scope; a container that cannot build
        # it would leave refusals log-only again.
        from bot.application.ports.entry_rejection_recorder import EntryRejectionRecorder
        from bot.infrastructure.persistence.repositories.sa_entry_rejections import (
            StandaloneEntryRejectionRecorder,
        )

        recorder = await container.get(EntryRejectionRecorder)
        assert isinstance(recorder, StandaloneEntryRejectionRecorder)


# Margin model wiring


class TestMarginModelWiring:
    @pytest.mark.asyncio
    async def test_cross_model_by_default(self, container: AsyncContainer):
        uc = await container.get(EvaluateExitsUseCase)
        assert uc._cross_margin_policy is not None
        assert uc._cross_margin_policy.maintenance_rate == Decimal("0.02")

    @pytest.mark.asyncio
    async def test_isolated_model_leaves_the_cross_policy_out(self):
        c = make_container({**TEST_CONFIG, "margin_model": "isolated"})
        try:
            uc = await c.get(EvaluateExitsUseCase)
            assert uc._cross_margin_policy is None
        finally:
            await c.close()
