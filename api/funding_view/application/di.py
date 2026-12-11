"""Dishka providers for funding_view."""

from __future__ import annotations

from dishka import Provider, Scope, provide

from api.api_platform.application.settings import ApiSettings
from api.funding_view.application.interactors.get_snapshot import (
    GetFundingSnapshotInteractor,
)
from api.funding_view.application.ports import FundingReaderPort, SnapshotCachePort
from api.funding_view.infrastructure.parquet_funding_reader import ParquetFundingReader
from api.funding_view.infrastructure.snapshot_cache import SnapshotCache
from api.funding_view.infrastructure.snapshot_prewarmer import SnapshotPrewarmer


class FundingViewProvider(Provider):
    scope = Scope.APP

    @provide
    def funding_reader(self, settings: ApiSettings) -> FundingReaderPort:
        return ParquetFundingReader(settings.funding_path)

    @provide
    def snapshot_cache(self, settings: ApiSettings) -> SnapshotCachePort:
        return SnapshotCache(settings.funding_path)

    @provide
    def get_snapshot_interactor(
        self,
        reader: FundingReaderPort,
        cache: SnapshotCachePort,
    ) -> GetFundingSnapshotInteractor:
        return GetFundingSnapshotInteractor(reader, cache)

    @provide
    def snapshot_prewarmer(
        self,
        interactor: GetFundingSnapshotInteractor,
    ) -> SnapshotPrewarmer:
        return SnapshotPrewarmer(interactor)
