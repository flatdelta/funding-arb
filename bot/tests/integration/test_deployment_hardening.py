"""Tests for deployment hardening: shutdown chain, heartbeat, log rotation."""

from __future__ import annotations

import contextlib
import logging
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.domain.value_objects.symbol import Exchange


# Shutdown chain


class TestGatewayShutdownChain:
    """RetryingGW.close() -> DryRunGW.close() -> QuoteSource.close()."""

    @pytest.mark.asyncio
    async def test_retrying_gateway_delegates_close(self) -> None:
        from bot.infrastructure.exchanges.retrying_gateway import RetryingGateway

        delegate = AsyncMock()
        delegate.exchange = Exchange("test")
        gw = RetryingGateway(delegate=delegate)

        await gw.close()

        delegate.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_dry_run_gateway_closes_quote_source(self) -> None:
        from bot.infrastructure.exchanges.dry_run_gateway import DryRunExchangeGateway
        from bot.tests.unit.application._fakes.ports import FakeFeeProvider

        quote_source = AsyncMock()
        gw = DryRunExchangeGateway(
            exchange_name=Exchange("test"),
            quote_source=quote_source,
            fee_provider=FakeFeeProvider(),
        )

        await gw.close()

        quote_source.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_full_chain_retrying_to_quote_source(self) -> None:
        """End-to-end: RetryingGW -> DryRunGW -> QuoteSource."""
        from bot.infrastructure.exchanges.dry_run_gateway import DryRunExchangeGateway
        from bot.infrastructure.exchanges.retrying_gateway import RetryingGateway
        from bot.tests.unit.application._fakes.ports import FakeFeeProvider

        quote_source = AsyncMock()
        dry_run = DryRunExchangeGateway(
            exchange_name=Exchange("aster"),
            quote_source=quote_source,
            fee_provider=FakeFeeProvider(),
        )
        retrying = RetryingGateway(delegate=dry_run)

        await retrying.close()

        quote_source.close.assert_awaited_once()


class TestTradabilityCheckerClose:
    @pytest.mark.asyncio
    async def test_closes_all_cached_clients(self) -> None:
        from bot.infrastructure.market_data.ccxt_tradability_checker import (
            CcxtTradabilityChecker,
        )

        checker = CcxtTradabilityChecker()

        client_a = AsyncMock()
        client_b = AsyncMock()
        checker._clients = {"aster": client_a, "binance": client_b}
        checker._loaded_exchanges = {"aster", "binance"}

        await checker.close()

        client_a.close.assert_awaited_once()
        client_b.close.assert_awaited_once()
        assert checker._clients == {}
        assert checker._loaded_exchanges == set()

    @pytest.mark.asyncio
    async def test_close_tolerates_failing_client(self) -> None:
        from bot.infrastructure.market_data.ccxt_tradability_checker import (
            CcxtTradabilityChecker,
        )

        checker = CcxtTradabilityChecker()

        good = AsyncMock()
        bad = AsyncMock()
        bad.close.side_effect = RuntimeError("connection lost")
        checker._clients = {"good": good, "bad": bad}

        await checker.close()  # should not raise

        good.close.assert_awaited_once()
        assert checker._clients == {}


# Heartbeat


class TestHeartbeat:
    def test_heartbeat_file_written(self, tmp_path: Path) -> None:
        """Simulate heartbeat write and verify content."""
        heartbeat = tmp_path / ".heartbeat"
        now = int(time.time())

        with contextlib.suppress(OSError):
            heartbeat.write_text(str(now))

        assert heartbeat.exists()
        written = int(heartbeat.read_text())
        assert abs(written - now) < 2

    def test_healthcheck_logic(self, tmp_path: Path) -> None:
        """The Docker healthcheck assertion: time.time() - heartbeat < 900."""
        heartbeat = tmp_path / ".heartbeat"
        heartbeat.write_text(str(int(time.time())))

        t = float(heartbeat.read_text())
        assert time.time() - t < 900

    def test_stale_heartbeat_fails_check(self, tmp_path: Path) -> None:
        """Stale heartbeat (>900s ago) triggers healthcheck failure."""
        heartbeat = tmp_path / ".heartbeat"
        stale = int(time.time()) - 1000
        heartbeat.write_text(str(stale))

        t = float(heartbeat.read_text())
        assert time.time() - t > 900  # would fail healthcheck


# Log rotation


class TestLogRotation:
    def test_rotating_handler_configured(self) -> None:
        import structlog

        from bot.infrastructure.logging import setup_logging

        try:
            setup_logging(level="WARNING", log_dir="/tmp/test_log_rotation")  # noqa: S108

            root = logging.getLogger()
            file_handlers = [h for h in root.handlers if isinstance(h, RotatingFileHandler)]

            assert len(file_handlers) == 1
            handler = file_handlers[0]
            assert handler.maxBytes == 50 * 1024 * 1024
            assert handler.backupCount == 5
        finally:
            # Why: setup_logging() globally installs a filtering bound logger
            # at WARNING, which silences INFO logs in unrelated tests that rely
            # on structlog.testing.capture_logs() (e.g. api timing tests).
            logging.getLogger().handlers.clear()
            structlog.reset_defaults()
