"""Per-mode SQLAlchemy engine + session-factory registry."""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from api.api_platform.application.errors import ModeNotConfiguredError
from api.api_platform.infrastructure.sqlalchemy_session import (
    build_read_only_engine,
    build_session_factory,
)


class BotEngineRegistry:
    def __init__(self, urls: Mapping[str, str]) -> None:
        self._urls: dict[str, str] = dict(urls)
        self._engines: dict[str, AsyncEngine] = {}
        self._factories: dict[str, async_sessionmaker[AsyncSession]] = {}

    def known_modes(self) -> set[str]:
        return set(self._urls)

    def session_factory_for(self, mode: str) -> async_sessionmaker[AsyncSession]:
        if mode not in self._urls:  # pragma: no cover - guard for unknown mode (covered by FastAPI 404 path)
            raise ModeNotConfiguredError(f"bot mode {mode!r} is not configured on this API")
        if mode not in self._engines:
            engine = build_read_only_engine(self._urls[mode])
            self._engines[mode] = engine
            self._factories[mode] = build_session_factory(engine)
        return self._factories[mode]

    async def aclose(self) -> None:
        for engine in self._engines.values():
            await engine.dispose()
        self._engines.clear()
        self._factories.clear()
