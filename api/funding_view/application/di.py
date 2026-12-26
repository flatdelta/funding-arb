"""Dishka providers for funding_view."""

from __future__ import annotations

from dishka import Provider, Scope, provide

from api.api_platform.application.settings import ApiSettings
from api.api_platform.infrastructure.price_snapshot import SNAPSHOT_FILENAME
from api.funding_view.application.interactors.get_snapshot import (
    GetFundingSnapshotInteractor,
)
from api.funding_view.application.interactors.get_spreads import GetSpreadsInteractor
from api.funding_view.application.interactors.get_venue_coverage import GetVenueCoverageInteractor
from api.funding_view.application.ports import (
    EngineRulesPort,
    FundingReaderPort,
    MarkPricesPort,
    SnapshotCachePort,
)
from api.funding_view.infrastructure.engine_rules_reader import EngineRulesReader
from api.funding_view.infrastructure.mark_prices_reader import MarkPricesReader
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
    def mark_prices(self, settings: ApiSettings) -> MarkPricesPort:
        return MarkPricesReader(settings.prices_path.parent / SNAPSHOT_FILENAME)

    @provide
    def engine_rules(self, settings: ApiSettings) -> EngineRulesPort:
        return EngineRulesReader(settings.engine_config_path)

    @provide
    def get_spreads_interactor(
        self,
        snapshot: GetFundingSnapshotInteractor,
        prices: MarkPricesPort,
        rules: EngineRulesPort,
    ) -> GetSpreadsInteractor:
        return GetSpreadsInteractor(snapshot, prices, rules)

    @provide
    def get_venue_coverage_interactor(
        self,
        snapshot: GetFundingSnapshotInteractor,
        prices: MarkPricesPort,
    ) -> GetVenueCoverageInteractor:
        return GetVenueCoverageInteractor(snapshot, prices)

    @provide
    def snapshot_prewarmer(
        self,
        interactor: GetFundingSnapshotInteractor,
    ) -> SnapshotPrewarmer:
        return SnapshotPrewarmer(interactor)
