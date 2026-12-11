"""SnapshotPrewarmer - start/stop lifecycle, periodic refresh, error tolerance."""

from __future__ import annotations

import asyncio

import pytest

from api.funding_view.infrastructure.snapshot_prewarmer import SnapshotPrewarmer


class _CountingInteractor:
    """Test double - counts ``execute`` calls without touching parquet."""

    def __init__(self, *, fail_first_n: int = 0) -> None:
        self.calls = 0
        self._fail_first_n = fail_first_n

    def execute(self) -> list[object]:
        self.calls += 1
        if self.calls <= self._fail_first_n:
            raise RuntimeError(f"forced failure #{self.calls}")
        return []


@pytest.mark.asyncio
async def test_start_primes_cache_synchronously() -> None:
    """``start`` must call execute once before returning so the first request after API startup never
    sees a cold call.
    """
    interactor = _CountingInteractor()
    prewarmer = SnapshotPrewarmer(interactor, interval_s=10.0)
    try:
        await prewarmer.start()
        assert interactor.calls == 1
    finally:
        await prewarmer.stop()


@pytest.mark.asyncio
async def test_loop_refreshes_on_interval() -> None:
    interactor = _CountingInteractor()
    prewarmer = SnapshotPrewarmer(interactor, interval_s=0.05)
    try:
        await prewarmer.start()
        # Wait long enough for ~3 ticks.
        await asyncio.sleep(0.2)
        # 1 priming call + at least 2 background refreshes.
        assert interactor.calls >= 3
    finally:
        await prewarmer.stop()


@pytest.mark.asyncio
async def test_stop_cancels_background_task_cleanly() -> None:
    interactor = _CountingInteractor()
    prewarmer = SnapshotPrewarmer(interactor, interval_s=0.01)
    await prewarmer.start()
    await asyncio.sleep(0.05)
    await prewarmer.stop()

    calls_at_stop = interactor.calls
    # No further calls after stop.
    await asyncio.sleep(0.05)
    assert interactor.calls == calls_at_stop


@pytest.mark.asyncio
async def test_start_is_idempotent() -> None:
    """Calling start twice mustn't spawn a second loop or double-prime."""
    interactor = _CountingInteractor()
    prewarmer = SnapshotPrewarmer(interactor, interval_s=10.0)
    try:
        await prewarmer.start()
        await prewarmer.start()
        # Only one priming call.
        assert interactor.calls == 1
    finally:
        await prewarmer.stop()


@pytest.mark.asyncio
async def test_stop_is_idempotent() -> None:
    interactor = _CountingInteractor()
    prewarmer = SnapshotPrewarmer(interactor, interval_s=10.0)
    await prewarmer.start()
    await prewarmer.stop()
    # Second stop is a no-op, must not raise.
    await prewarmer.stop()


@pytest.mark.asyncio
async def test_loop_survives_interactor_errors() -> None:
    """A single failing refresh must not kill the periodic loop."""
    interactor = _CountingInteractor(fail_first_n=1)
    prewarmer = SnapshotPrewarmer(interactor, interval_s=0.02)
    try:
        # ``start`` primes synchronously - that priming call fails.
        await prewarmer.start()
        await asyncio.sleep(0.1)
        # The loop kept running and made several successful calls afterwards.
        assert interactor.calls >= 3
    finally:
        await prewarmer.stop()


def test_invalid_interval_rejected() -> None:
    interactor = _CountingInteractor()
    with pytest.raises(ValueError, match="positive"):
        SnapshotPrewarmer(interactor, interval_s=0)
    with pytest.raises(ValueError, match="positive"):
        SnapshotPrewarmer(interactor, interval_s=-1.0)


@pytest.mark.asyncio
async def test_di_provider_resolves_prewarmer(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """``FundingViewProvider`` must wire the prewarmer with the configured interactor so the lifespan
    hook can ``await container.get(SnapshotPrewarmer)``.
    """
    from dishka import make_async_container
    from pydantic import SecretStr

    from api.api_platform.application.di import ApiPlatformProvider
    from api.api_platform.application.settings import ApiSettings
    from api.funding_view.application.di import FundingViewProvider
    from api.tests.conftest import TEST_TOKEN

    settings = ApiSettings(
        bearer_token=SecretStr(TEST_TOKEN),
        funding_path=tmp_path / "missing",
    )
    container = make_async_container(ApiPlatformProvider(settings), FundingViewProvider())
    try:
        prewarmer = await container.get(SnapshotPrewarmer)
        assert isinstance(prewarmer, SnapshotPrewarmer)
    finally:
        await container.close()
