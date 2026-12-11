"""Use cases - application-level orchestrators of domain services."""

from bot.application.ports.funding_ledger import FundingLedger
from bot.application.ports.watermark_store import InversionWatermarkStore
from bot.application.use_cases.accrue_funding import (
    AccrueFundingResult,
    AccrueFundingUseCase,
)
from bot.application.use_cases.close_position import (
    Closed,
    CloseDecision,
    CloseFailure,
    CloseOutcome,
    ClosePositionUseCase,
    CloseRequest,
)
from bot.application.use_cases.evaluate_exits import (
    EvaluateExitsResult,
    EvaluateExitsUseCase,
    ExitEvaluation,
)
from bot.application.use_cases.open_position import (
    HalfOpen,
    OpenDecision,
    Opened,
    OpenOutcome,
    OpenPositionUseCase,
    OpenRequest,
    Rejected,
)
from bot.application.use_cases.scan_opportunities import (
    ScanOpportunitiesUseCase,
    ScanRequest,
    ScanResult,
)


__all__ = [
    "AccrueFundingResult",
    "AccrueFundingUseCase",
    "CloseDecision",
    "CloseFailure",
    "CloseOutcome",
    "ClosePositionUseCase",
    "CloseRequest",
    "Closed",
    "EvaluateExitsResult",
    "EvaluateExitsUseCase",
    "ExitEvaluation",
    "FundingLedger",
    "HalfOpen",
    "InversionWatermarkStore",
    "OpenDecision",
    "OpenOutcome",
    "OpenPositionUseCase",
    "OpenRequest",
    "Opened",
    "Rejected",
    "ScanOpportunitiesUseCase",
    "ScanRequest",
    "ScanResult",
]
