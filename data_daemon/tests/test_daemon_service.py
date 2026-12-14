"""Tests for DaemonService tick orchestration."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from data_daemon.application.daemon_service import (
    IDLE_PHASE,
    PHASE_BUDGET_SEC,
    DaemonService,
)
from data_daemon.application.settings import DaemonSettings
from data_daemon.tests import FakeConnection, FakeHeartbeatWriter


def _make_daemon(
    *,
    funding_handler: AsyncMock | None = None,
    prices_handler: AsyncMock | None = None,
    liquidity_handler: AsyncMock | None = None,
    connections: list | None = None,
) -> DaemonService:
    """Build a DaemonService with mock handlers for tick testing."""
    settings = DaemonSettings(
        check_interval_sec=1,
        funding_collect_interval_min=15,
    )

    fh = funding_handler or AsyncMock(execute=AsyncMock(return_value=10))
    ph = prices_handler or AsyncMock(execute=AsyncMock(return_value=5))
    lh = liquidity_handler or AsyncMock(
        execute=AsyncMock(return_value=3),
        persist_watchlist=MagicMock(),
    )

    return DaemonService(
        settings=settings,
        connections=connections or [],
        heartbeat_writer=FakeHeartbeatWriter(),
        funding_handler=fh,
        prices_handler=ph,
        liquidity_handler=lh,
    )


class TestFirstTick:
    """First tick: all schedulers are fresh, everything runs."""

    @pytest.mark.asyncio
    async def test_collects_funding(self) -> None:
        fh = AsyncMock(execute=AsyncMock(return_value=10))
        daemon = _make_daemon(funding_handler=fh)

        await daemon._tick()

        fh.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_collects_prices(self) -> None:
        ph = AsyncMock(execute=AsyncMock(return_value=5))
        daemon = _make_daemon(prices_handler=ph)

        await daemon._tick()

        ph.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_collects_liquidity(self) -> None:
        lh = AsyncMock(
            execute=AsyncMock(return_value=3),
            persist_watchlist=MagicMock(),
        )
        daemon = _make_daemon(liquidity_handler=lh)

        await daemon._tick()

        lh.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_writes_heartbeat(self) -> None:
        daemon = _make_daemon()

        await daemon._tick()

        hb_writer: FakeHeartbeatWriter = daemon._heartbeat  # type: ignore[assignment]
        assert hb_writer.write_count == 1
        assert hb_writer.last is not None
        assert hb_writer.last.tick == 1


class TestSecondImmediateTick:
    """Second tick immediately after first: funding debounced, prices debounced."""

    @pytest.mark.asyncio
    async def test_funding_skipped_within_interval(self) -> None:
        fh = AsyncMock(execute=AsyncMock(return_value=10))
        daemon = _make_daemon(funding_handler=fh)

        await daemon._tick()  # first tick - runs
        await daemon._tick()  # immediate second - funding debounced

        # Funding ran on first tick, skipped on second
        assert fh.execute.call_count == 1

    @pytest.mark.asyncio
    async def test_prices_skipped_same_hour(self) -> None:
        ph = AsyncMock(execute=AsyncMock(return_value=5))
        daemon = _make_daemon(prices_handler=ph)

        await daemon._tick()  # first tick - runs
        await daemon._tick()  # immediate second - same hour, skipped

        assert ph.execute.call_count == 1

    @pytest.mark.asyncio
    async def test_heartbeat_increments(self) -> None:
        daemon = _make_daemon()

        await daemon._tick()
        await daemon._tick()

        hb_writer: FakeHeartbeatWriter = daemon._heartbeat  # type: ignore[assignment]
        assert hb_writer.last is not None
        assert hb_writer.last.tick == 2
        assert hb_writer.write_count == 2


class TestShutdown:
    """Shutdown persists watchlist and closes all connections."""

    @pytest.mark.asyncio
    async def test_persists_watchlist(self) -> None:
        lh = AsyncMock(
            execute=AsyncMock(return_value=0),
            persist_watchlist=MagicMock(),
        )
        daemon = _make_daemon(liquidity_handler=lh)

        await daemon._shutdown()

        lh.persist_watchlist.assert_called_once()

    @pytest.mark.asyncio
    async def test_closes_all_connections(self) -> None:
        conns = [FakeConnection(), FakeConnection()]
        daemon = _make_daemon(connections=conns)

        await daemon._shutdown()

        assert all(c.closed for c in conns)

    @pytest.mark.asyncio
    async def test_connection_error_does_not_crash(self) -> None:
        """One connection fails to close - others still get closed."""

        class _FailingClose(FakeConnection):
            async def close(self) -> None:
                raise RuntimeError("stuck")

        good = FakeConnection()
        bad = _FailingClose()

        daemon = _make_daemon(connections=[bad, good])

        await daemon._shutdown()

        assert good.closed


class TestPhaseTelemetry:
    """`tick` counts COMPLETED ticks, so on its own it cannot tell a wedged loop from a phase still
    running.
    """

    @pytest.mark.asyncio
    async def test_the_heartbeat_names_the_phase_while_it_runs(self) -> None:
        writer = FakeHeartbeatWriter()
        seen: list[str | None] = []

        async def slow_liquidity() -> int:
            # Whatever the heartbeat writer would report right now.
            seen.append(daemon._phase)
            return 3

        lh = AsyncMock(execute=slow_liquidity, persist_watchlist=MagicMock())
        daemon = _make_daemon(liquidity_handler=lh)
        daemon._heartbeat = writer

        await daemon._tick()

        assert seen == ["liquidity"]

    @pytest.mark.asyncio
    async def test_it_returns_to_idle_after_the_tick(self) -> None:
        daemon = _make_daemon()

        await daemon._tick()

        assert daemon._phase == IDLE_PHASE
        assert daemon._phase_started is None

    @pytest.mark.asyncio
    async def test_a_failing_phase_still_returns_to_idle(self) -> None:
        """A phantom phase left running forever would read to the phase-stuck alert as a wedge that
        never clears.
        """
        lh = AsyncMock(
            execute=AsyncMock(side_effect=RuntimeError("venue down")),
            persist_watchlist=MagicMock(),
        )
        daemon = _make_daemon(liquidity_handler=lh)

        await daemon._tick()  # the handler's error is caught and logged

        assert daemon._phase == IDLE_PHASE
        assert daemon._phase_started is None

    @pytest.mark.asyncio
    async def test_the_heartbeat_carries_the_phase_fields(self) -> None:
        writer = FakeHeartbeatWriter()
        daemon = _make_daemon()
        daemon._heartbeat = writer

        await daemon._tick()

        assert writer.last is not None
        assert writer.last.phase == IDLE_PHASE
        assert writer.last.phase_started_at is None
        assert writer.last.phase_overruns == 0

    @pytest.mark.asyncio
    async def test_an_overrunning_phase_is_counted_once(self) -> None:
        from datetime import UTC, datetime, timedelta

        daemon = _make_daemon()
        daemon._phase = "liquidity"
        daemon._phase_started = datetime.now(UTC) - timedelta(seconds=PHASE_BUDGET_SEC["liquidity"] + 1)
        daemon._phase_counted = False

        daemon._note_overrun()
        daemon._note_overrun()  # still the same phase - not counted twice

        assert daemon._phase_overruns == 1
        assert daemon._last_overrun_phase == "liquidity"

    @pytest.mark.asyncio
    async def test_a_phase_inside_its_budget_is_not_counted(self) -> None:
        from datetime import UTC, datetime, timedelta

        daemon = _make_daemon()
        daemon._phase = "liquidity"
        daemon._phase_started = datetime.now(UTC) - timedelta(seconds=5)

        daemon._note_overrun()

        assert daemon._phase_overruns == 0

    @pytest.mark.asyncio
    async def test_an_overrun_is_counted_not_cancelled(self) -> None:
        """Aborting an hourly collection to sharpen a metric would throw away the cycle's data - a
        worse outcome than a late number.
        """
        from datetime import UTC, datetime, timedelta

        finished = False

        async def long_liquidity() -> int:
            nonlocal finished
            daemon._phase_started = datetime.now(UTC) - timedelta(seconds=PHASE_BUDGET_SEC["liquidity"] + 1)
            daemon._note_overrun()
            finished = True
            return 3

        lh = AsyncMock(execute=long_liquidity, persist_watchlist=MagicMock())
        daemon = _make_daemon(liquidity_handler=lh)

        await daemon._tick()

        assert finished, "the overrunning phase ran to completion"
        assert daemon._phase_overruns == 1

    @pytest.mark.asyncio
    async def test_the_heartbeat_loop_writes_without_a_tick(self) -> None:
        """The whole point: liveness that keeps answering while a phase runs, and stops only when the
        event loop does.
        """
        import asyncio

        writer = FakeHeartbeatWriter()
        daemon = _make_daemon()
        daemon._heartbeat = writer
        daemon._settings = DaemonSettings(
            check_interval_sec=1,
            funding_collect_interval_min=15,
            heartbeat_interval_sec=0.01,  # type: ignore[arg-type]
        )

        task = asyncio.create_task(daemon._heartbeat_loop())
        await asyncio.sleep(0.05)
        daemon.request_stop()
        await task

        assert writer.write_count >= 2, "no tick ran, yet liveness kept being written"


class TestStopRequest:
    """A stop request ends the daemon within seconds whatever it is doing."""

    @staticmethod
    async def _run_and_stop(daemon: DaemonService, *, after: float = 0.05) -> None:
        import asyncio

        daemon._install_signal_handlers = lambda: None  # type: ignore[method-assign]
        task = asyncio.create_task(daemon.run())
        await asyncio.sleep(after)
        daemon.request_stop()
        await asyncio.wait_for(task, timeout=2)

    @pytest.mark.asyncio
    async def test_the_handlers_go_in_before_the_venues_connect(self) -> None:
        order: list[str] = []

        class _Recording(FakeConnection):
            async def connect(self) -> None:
                order.append("connect")

        daemon = _make_daemon(connections=[_Recording()])
        daemon._install_signal_handlers = lambda: order.append("signals")  # type: ignore[method-assign]
        daemon.request_stop()

        await daemon.run()

        assert order[0] == "signals"

    @pytest.mark.asyncio
    async def test_a_stop_while_connecting_skips_the_tick_and_still_shuts_down(self) -> None:
        import asyncio

        class _NeverConnects(FakeConnection):
            async def connect(self) -> None:
                await asyncio.Event().wait()

        funding = AsyncMock(execute=AsyncMock(return_value=0))
        conn = _NeverConnects()
        daemon = _make_daemon(funding_handler=funding, connections=[conn])

        await self._run_and_stop(daemon)

        funding.execute.assert_not_awaited()
        assert conn.closed, "shutdown ran: the connection was closed"

    @pytest.mark.asyncio
    async def test_a_stop_during_the_first_tick_cancels_the_phase(self) -> None:
        import asyncio

        cancelled = False

        async def _hangs() -> int:
            nonlocal cancelled
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled = True
                raise
            return 0  # pragma: no cover - never reached

        liquidity = AsyncMock(execute=AsyncMock(return_value=0), persist_watchlist=MagicMock())
        daemon = _make_daemon(funding_handler=AsyncMock(execute=_hangs), liquidity_handler=liquidity)

        await self._run_and_stop(daemon)

        assert cancelled, "the running phase was cancelled, not waited for"
        assert daemon._phase == IDLE_PHASE
        liquidity.persist_watchlist.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_stop_during_a_later_tick_cancels_it_too(self) -> None:
        import asyncio

        calls = 0

        async def _tick() -> None:
            nonlocal calls
            calls += 1
            if calls > 1:
                await asyncio.Event().wait()

        daemon = _make_daemon()
        daemon._settings = DaemonSettings(
            check_interval_sec=0.01,  # type: ignore[arg-type]
            funding_collect_interval_min=15,
        )
        daemon._tick = _tick  # type: ignore[method-assign]

        await self._run_and_stop(daemon, after=0.1)

        assert calls == 2, "the first tick finished, the second was interrupted"

    @pytest.mark.asyncio
    async def test_a_stop_between_ticks_ends_the_wait(self) -> None:
        daemon = _make_daemon()

        await self._run_and_stop(daemon)

        assert daemon._tick_count == 1

    @pytest.mark.asyncio
    async def test_work_that_swallows_the_cancellation_is_left_behind(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio

        from data_daemon.application import daemon_service

        monkeypatch.setattr(daemon_service, "STOP_GRACE_SEC", 0.05)

        async def _stubborn() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(30)

        daemon = _make_daemon()
        daemon.request_stop()

        finished = await asyncio.wait_for(daemon._unless_stopped(_stubborn()), timeout=2)

        assert finished is False

    @pytest.mark.asyncio
    async def test_a_failure_in_the_work_still_surfaces(self) -> None:
        async def _fails() -> None:
            raise RuntimeError("venue down")

        daemon = _make_daemon()

        with pytest.raises(RuntimeError, match="venue down"):
            await daemon._unless_stopped(_fails())
