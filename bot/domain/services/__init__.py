"""Domain services - stateless business logic classes."""

from bot.domain.services.composite_scorer import CompositeScorer
from bot.domain.services.config import (
    ExitConfig,
    FeeSchedule,
    FilterConfig,
    ScoringConfig,
    ScoringWeights,
)
from bot.domain.services.entry_validator import (
    EntryDecision,
    EntryValidator,
    RejectionReason,
)
from bot.domain.services.exit_policy import ExitDecision, ExitPolicy, ExitTick
from bot.domain.services.opportunity_filter import OpportunityFilter
from bot.domain.services.rate_persistence import (
    CurrentSpread,
    RatePersistenceService,
    RateStatistics,
)
from bot.domain.services.rate_series import RateSample, RateSeries


__all__ = [
    "CompositeScorer",
    "CurrentSpread",
    "EntryDecision",
    "EntryValidator",
    "ExitConfig",
    "ExitDecision",
    "ExitPolicy",
    "ExitTick",
    "FeeSchedule",
    "FilterConfig",
    "OpportunityFilter",
    "RatePersistenceService",
    "RateSample",
    "RateSeries",
    "RateStatistics",
    "RejectionReason",
    "RejectionReason",
    "ScoringConfig",
    "ScoringWeights",
]
