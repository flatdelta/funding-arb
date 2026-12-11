"""Market-list stability registry - the venue-collapse detector."""

from __future__ import annotations

from dataclasses import dataclass

from structlog import get_logger

from bot.domain.value_objects.symbol import Exchange


logger = get_logger()

# A refresh that loses more than this fraction of the previous list is a
# collapse. See module docstring for the calibration measurement.
COLLAPSE_FRACTION = 0.30

# Consecutive sane loads (hourly cadence) required before entries resume.
STABLE_LOADS_TO_RECOVER = 3


@dataclass
class _VenueState:
    unstable: bool = False
    sane_streak: int = 0


class MarketListStabilityRegistry:
    """One instance per process; both symbol-filters loaders report here."""

    def __init__(self) -> None:
        self._states: dict[str, _VenueState] = {}

    def report_load(self, exchange_name: str, *, previous_count: int, new_count: int) -> None:
        state = self._states.setdefault(exchange_name, _VenueState())
        collapsed = previous_count > 0 and new_count < previous_count * (1 - COLLAPSE_FRACTION)
        if collapsed:
            if not state.unstable:
                logger.warning(
                    "market_list_collapsed",
                    exchange=exchange_name,
                    previous_count=previous_count,
                    new_count=new_count,
                    entries_held_until=f"{STABLE_LOADS_TO_RECOVER} consecutive sane loads",
                )
            state.unstable = True
            state.sane_streak = 0
            return
        if state.unstable:
            state.sane_streak += 1
            if state.sane_streak >= STABLE_LOADS_TO_RECOVER:
                state.unstable = False
                state.sane_streak = 0
                logger.info(
                    "market_list_recovered",
                    exchange=exchange_name,
                    new_count=new_count,
                )

    def is_unstable(self, exchange: Exchange) -> bool:
        state = self._states.get(exchange.name)
        return state.unstable if state is not None else False
