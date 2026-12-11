"""PersistenceProvider - database, UoW, and all repository wiring."""

from dishka import Provider, Scope, provide
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from bot.application.ports.entry_rejection_recorder import EntryRejectionRecorder
from bot.application.ports.event_bus import EventBus
from bot.application.ports.funding_interval_provider import FundingIntervalProvider
from bot.application.ports.funding_ledger import FundingLedger
from bot.application.ports.position_repository import PositionRepository
from bot.application.ports.rate_repository import RateRepository
from bot.application.ports.watermark_store import InversionWatermarkStore
from bot.di.types import UowFactory
from bot.infrastructure.config.loader import AppSettings
from bot.infrastructure.market_data.parquet_rate_repository import ParquetRateRepository
from bot.infrastructure.persistence.database import build_engine, build_session_factory
from bot.infrastructure.persistence.repositories.sa_entry_rejections import (
    StandaloneEntryRejectionRecorder,
)
from bot.infrastructure.persistence.repositories.standalone_reader import (
    StandalonePositionReader,
)
from bot.infrastructure.persistence.repositories.standalone_stores import (
    StandaloneFundingLedger,
    StandaloneWatermarkStore,
)
from bot.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork


class PersistenceProvider(Provider):
    """APP-scoped: engine, session factory, UoW factory, all repos."""

    scope = Scope.APP

    @provide
    def engine(self, settings: AppSettings) -> AsyncEngine:
        return build_engine(settings.state_db_url)

    @provide
    def session_factory(self, engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
        return build_session_factory(engine)

    @provide
    def uow_factory(
        self,
        sf: async_sessionmaker[AsyncSession],
        bus: EventBus,
    ) -> UowFactory:
        def _create() -> SqlAlchemyUnitOfWork:
            return SqlAlchemyUnitOfWork(session_factory=sf, event_bus=bus)

        return _create

    @provide
    def position_reader(self, sf: async_sessionmaker[AsyncSession]) -> PositionRepository:
        return StandalonePositionReader(sf)

    @provide
    def rate_repository(
        self,
        settings: AppSettings,
        interval_provider: FundingIntervalProvider,
    ) -> RateRepository:
        return ParquetRateRepository(
            funding_path=settings.data.funding_rates_path,
            interval_provider=interval_provider,
            retention_days=settings.data.funding_cache_retention_days,
        )

    @provide
    def watermark_store(self, sf: async_sessionmaker[AsyncSession]) -> InversionWatermarkStore:
        return StandaloneWatermarkStore(sf)

    @provide
    def entry_rejection_recorder(self, sf: async_sessionmaker[AsyncSession]) -> EntryRejectionRecorder:
        return StandaloneEntryRejectionRecorder(sf)

    @provide
    def funding_ledger(self, sf: async_sessionmaker[AsyncSession]) -> FundingLedger:
        return StandaloneFundingLedger(sf)
