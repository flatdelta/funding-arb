"""DomainServicesProvider - wires stateless domain services."""

from dishka import Provider, Scope, provide

from bot.application.settings import AppSettings
from bot.domain.services.composite_scorer import CompositeScorer
from bot.domain.services.config import (
    ExitConfig,
    FilterConfig,
    ScoringConfig,
)
from bot.domain.services.entry_validator import EntryValidator
from bot.domain.services.exit_policy import ExitPolicy
from bot.domain.services.opportunity_filter import OpportunityFilter
from bot.domain.services.position_sizer import PositionSizer
from bot.domain.services.rate_persistence import RatePersistenceService
from bot.domain.value_objects.percentages import Ratio, SlippagePct


class DomainServicesProvider(Provider):
    """APP-scoped stateless domain services."""

    scope = Scope.APP

    @provide
    def rate_persistence_service(self) -> RatePersistenceService:
        return RatePersistenceService()

    @provide
    def composite_scorer(self, cfg: ScoringConfig) -> CompositeScorer:
        return CompositeScorer(cfg)

    @provide
    def opportunity_filter(self, cfg: FilterConfig) -> OpportunityFilter:
        return OpportunityFilter(cfg)

    @provide
    def exit_policy(self, cfg: ExitConfig) -> ExitPolicy:
        return ExitPolicy(cfg)

    @provide
    def entry_validator(self, cfg: FilterConfig, settings: AppSettings) -> EntryValidator:
        return EntryValidator(
            filter_config=cfg,
            min_score=Ratio(settings.min_entry_score),
            min_liquidity=Ratio.from_fraction("0.5"),
            live_basis_slippage_tolerance=SlippagePct.from_percent("0.1"),
        )

    @provide
    def position_sizer(self) -> PositionSizer:
        return PositionSizer()
