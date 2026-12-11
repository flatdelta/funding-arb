"""MonitorPositionLegsUseCase - runtime delisting / vanished-leg detector."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import structlog

from bot.application.ports.position_repository import PositionRepository
from bot.application.ports.tradability_checker import TradabilityChecker
from bot.application.use_cases.reconcile_startup import ExchangePositionChecker
from bot.domain.entities.position import Position
from bot.domain.value_objects.symbol import Exchange


log = structlog.get_logger("bot.use_cases.monitor_position_legs")


# The leg is gone from the venue's market list - its own answer, not our
# inference. One-sided exposure that will not resolve itself.
REASON_NOT_LISTED = "not_listed"

# The leg is still listed but the venue will not quote it.
REASON_UNQUOTABLE = "unquotable"


class MarketListing:
    """The subset of TradabilityChecker this use case needs."""

    def __init__(self, checker: TradabilityChecker) -> None:
        self._checker = checker
        self._is_listed = getattr(checker, "is_listed", None)
        if self._is_listed is None:
            log.warning(
                "leg_monitor_listing_check_unavailable",
                checker=type(checker).__name__,
                reason="no is_listed(); market-list half disabled, probe still active",
            )

    def is_delisted(self, exchange: Exchange, symbol: object) -> bool:
        if self._is_listed is None:
            return False
        is_loaded = getattr(self._checker, "is_loaded", None)
        if is_loaded is None or not is_loaded(exchange):
            return False
        return not self._is_listed(symbol, exchange)


@dataclass(frozen=True, slots=True)
class VanishedLeg:
    """One open position with at least one leg the venue is not serving."""

    position: Position
    missing_exchange: Exchange
    both_missing: bool
    reason: str = REASON_NOT_LISTED
    detail: str | None = None


class MonitorPositionLegsUseCase:
    """Check both legs of every OPEN position; report the ones the venue is not serving."""

    def __init__(
        self,
        *,
        positions: PositionRepository,
        checker: ExchangePositionChecker,
        tradability: TradabilityChecker | None = None,
    ) -> None:
        self._positions = positions
        self._checker = checker
        # Optional so the backtester and the older unit tests keep working with
        # the probe alone; production always passes it.
        self._listing = MarketListing(tradability) if tradability is not None else None

    async def execute(self) -> list[VanishedLeg]:
        open_positions: Sequence[Position] = await self._positions.list_open()
        alarms: list[VanishedLeg] = []
        for pos in open_positions:
            long_ex, short_ex = pos.pair.long_exchange, pos.pair.short_exchange

            long_delisted = self._is_delisted(long_ex, pos.symbol)
            short_delisted = self._is_delisted(short_ex, pos.symbol)
            if long_delisted or short_delisted:
                alarms.append(
                    VanishedLeg(
                        position=pos,
                        missing_exchange=long_ex if long_delisted else short_ex,
                        both_missing=long_delisted and short_delisted,
                        reason=REASON_NOT_LISTED,
                    )
                )
                continue

            long_probe = await self._checker.probe_leg(long_ex, pos.symbol)
            short_probe = await self._checker.probe_leg(short_ex, pos.symbol)
            if long_probe.quotable and short_probe.quotable:
                continue

            # The venue saying "no such symbol" is as authoritative as its
            # market list; anything else is the ambiguous middle.
            gone_long, gone_short = long_probe.unknown_symbol, short_probe.unknown_symbol
            if gone_long or gone_short:
                alarms.append(
                    VanishedLeg(
                        position=pos,
                        missing_exchange=long_ex if gone_long else short_ex,
                        both_missing=gone_long and gone_short,
                        reason=REASON_NOT_LISTED,
                    )
                )
                continue

            bad = long_probe if not long_probe.quotable else short_probe
            alarms.append(
                VanishedLeg(
                    position=pos,
                    missing_exchange=long_ex if not long_probe.quotable else short_ex,
                    both_missing=not long_probe.quotable and not short_probe.quotable,
                    reason=REASON_UNQUOTABLE,
                    detail=bad.error,
                )
            )
        return alarms

    def _is_delisted(self, exchange: Exchange, symbol: object) -> bool:
        return self._listing is not None and self._listing.is_delisted(exchange, symbol)
