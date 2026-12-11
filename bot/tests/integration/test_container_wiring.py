from __future__ import annotations

import pytest

from bot.application.use_cases.accrue_funding import AccrueFundingUseCase
from bot.application.use_cases.close_position import ClosePositionUseCase
from bot.application.use_cases.evaluate_exits import EvaluateExitsUseCase
from bot.application.use_cases.monitor_position_legs import MonitorPositionLegsUseCase
from bot.application.use_cases.open_position import OpenPositionUseCase
from bot.application.use_cases.reconcile_startup import StartupReconciler
from bot.application.use_cases.scan_opportunities import ScanOpportunitiesUseCase
from bot.di.container import make_container
from bot.domain.services.position_sizer import PositionSizer
from bot.infrastructure.config.loader import AppSettings


# Minimal config that passes AppSettings validation and provides enough
# structure for DI resolution.
_TEST_CONFIG = {
    "dry_run": True,
    "max_positions": 4,
    "max_per_exchange": 3,
    "position_size_usd": 600,
    "leverage": 3,
    "scan_interval_sec": 300,
    "monitor_interval_sec": 60,
    "trading_dex": ["aster"],
    "trading_cex": ["okx"],
    "state_db_url": "postgresql+psycopg://stub:stub@localhost:5432/stub",  # pragma: allowlist secret
    "log_file": "logs/test.log",
    "funding_csv": "/dev/null",  # empty CSV - no data, but parseable
}


@pytest.mark.asyncio
async def test_container_resolves_all_use_cases():
    """Every use case must be resolvable from the container without errors."""
    container = make_container(_TEST_CONFIG)
    try:
        settings = await container.get(AppSettings)
        assert settings.dry_run is True
        assert settings.max_positions == 4

        # All use cases must resolve without raising
        scan = await container.get(ScanOpportunitiesUseCase)
        assert scan is not None

        open_uc = await container.get(OpenPositionUseCase)
        assert open_uc is not None

        close_uc = await container.get(ClosePositionUseCase)
        assert close_uc is not None

        evaluate_uc = await container.get(EvaluateExitsUseCase)
        assert evaluate_uc is not None

        accrue_uc = await container.get(AccrueFundingUseCase)
        assert accrue_uc is not None

        reconciler = await container.get(StartupReconciler)
        assert reconciler is not None

        leg_monitor = await container.get(MonitorPositionLegsUseCase)
        assert leg_monitor is not None

        sizer = await container.get(PositionSizer)
        assert sizer is not None
    finally:
        await container.close()


@pytest.mark.asyncio
async def test_container_resolves_same_singleton():
    """APP-scoped providers must return the same instance on repeated gets."""
    container = make_container(_TEST_CONFIG)
    try:
        settings1 = await container.get(AppSettings)
        settings2 = await container.get(AppSettings)
        assert settings1 is settings2

        scan1 = await container.get(ScanOpportunitiesUseCase)
        scan2 = await container.get(ScanOpportunitiesUseCase)
        assert scan1 is scan2
    finally:
        await container.close()


@pytest.mark.asyncio
async def test_phase_x_disabled_by_default_executor_wired_but_dormant():
    """Default config keeps `maker_execution_enabled=false`; the executor must still be wired into both
    use cases (always present), and the MakerConfig.enabled must reflect the flag.
    """
    from bot.application.ports.executor import ExecutorPort
    from bot.application.services.maker_execution_policy import MakerConfig
    from bot.infrastructure.execution.dry_run_executor import DryRunExecutor

    container = make_container(_TEST_CONFIG)
    try:
        settings = await container.get(AppSettings)
        assert settings.maker_execution_enabled is False  # default

        executor = await container.get(ExecutorPort)
        assert isinstance(executor, DryRunExecutor)  # DRY_RUN mode resolves to DryRun adapter

        maker_cfg = await container.get(MakerConfig)
        assert maker_cfg.enabled is False  # config flag forwarded into policy DTO

        open_uc = await container.get(OpenPositionUseCase)
        # Use case carries the same executor + config the container produced -
        # not None, not a different instance.
        assert open_uc._executor is executor
        assert open_uc._maker_config is maker_cfg

        close_uc = await container.get(ClosePositionUseCase)
        assert close_uc._executor is executor
        assert close_uc._maker_config is maker_cfg
    finally:
        await container.close()


@pytest.mark.asyncio
async def test_phase_x_enabled_propagates_through_di():
    """Flipping `maker_execution_enabled=true` in raw_config makes the MakerConfig resolve as enabled."""
    from bot.application.services.maker_execution_policy import MakerConfig

    cfg = {**_TEST_CONFIG, "maker_execution_enabled": True}
    container = make_container(cfg)
    try:
        settings = await container.get(AppSettings)
        assert settings.maker_execution_enabled is True

        maker_cfg = await container.get(MakerConfig)
        assert maker_cfg.enabled is True
        # Defaults for the other knobs.
        assert maker_cfg.fallback_to_market is True
        assert maker_cfg.hedge_sync_strict is False
        assert maker_cfg.hedge_sync_extra_timeout_sec == 2

        open_uc = await container.get(OpenPositionUseCase)
        assert open_uc._maker_config.enabled is True

        close_uc = await container.get(ClosePositionUseCase)
        assert close_uc._maker_config.enabled is True
    finally:
        await container.close()


@pytest.mark.asyncio
async def test_maker_kill_switch_monitor_resolves():
    """MakerKillSwitchMonitor + its config + the MakerHaltSwitch must resolve through DI."""
    from bot.application.services.maker_kill_switch import (
        MakerKillSwitchConfig,
        MakerKillSwitchMonitor,
    )
    from bot.infrastructure.safety.file_halt_switch import MakerHaltSwitch

    container = make_container(_TEST_CONFIG)
    try:
        cfg = await container.get(MakerKillSwitchConfig)
        # Defaults from AppSettings - keep these in sync with settings.py.
        assert cfg.window_hours == 24
        assert cfg.min_fills_for_decision == 10

        switch = await container.get(MakerHaltSwitch)
        assert isinstance(switch, MakerHaltSwitch)
        # Default file path; not armed at start.
        assert not await switch.is_halted()

        monitor = await container.get(MakerKillSwitchMonitor)
        assert monitor is not None
    finally:
        await container.close()


@pytest.mark.asyncio
async def test_phase_x_maker_config_knobs_forwarded():
    """Non-default tuning knobs in raw_config flow into the MakerConfig that the executor consults."""
    from bot.application.services.maker_execution_policy import MakerConfig

    cfg = {
        **_TEST_CONFIG,
        "maker_execution_enabled": True,
        "maker_fallback_to_market": False,
        "maker_hedge_sync_strict": True,
        "maker_hedge_sync_extra_timeout_sec": 5,
    }
    container = make_container(cfg)
    try:
        maker_cfg = await container.get(MakerConfig)
        assert maker_cfg.enabled is True
        assert maker_cfg.fallback_to_market is False
        assert maker_cfg.hedge_sync_strict is True
        assert maker_cfg.hedge_sync_extra_timeout_sec == 5
    finally:
        await container.close()
