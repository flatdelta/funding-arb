"""MarketListStabilityRegistry: collapse detection + recovery."""

from __future__ import annotations

from bot.domain.value_objects.symbol import Exchange
from bot.infrastructure.market_data.market_stability import (
    STABLE_LOADS_TO_RECOVER,
    MarketListStabilityRegistry,
)


_PHEMEX = Exchange("phemex")


def test_fresh_venue_is_stable() -> None:
    reg = MarketListStabilityRegistry()
    assert reg.is_unstable(_PHEMEX) is False
    # First-ever load (previous_count == 0) can never be a collapse - a restart
    # must not flag every venue on its first sane load.
    reg.report_load("phemex", previous_count=0, new_count=969)
    assert reg.is_unstable(_PHEMEX) is False


def test_collapse_flags_the_venue() -> None:
    reg = MarketListStabilityRegistry()
    reg.report_load("phemex", previous_count=969, new_count=7)
    assert reg.is_unstable(_PHEMEX) is True


def test_benign_drift_does_not_trip() -> None:
    reg = MarketListStabilityRegistry()
    # aster-class listing drift (538 -> 551 measured) and a 29% dip both stay
    # under the 30% wire.
    reg.report_load("aster", previous_count=551, new_count=538)
    assert reg.is_unstable(Exchange("aster")) is False
    reg.report_load("aster", previous_count=100, new_count=71)
    assert reg.is_unstable(Exchange("aster")) is False


def test_recovery_needs_consecutive_sane_loads() -> None:
    reg = MarketListStabilityRegistry()
    reg.report_load("phemex", previous_count=969, new_count=7)
    for i in range(STABLE_LOADS_TO_RECOVER - 1):
        reg.report_load("phemex", previous_count=7 if i == 0 else 969, new_count=969)
        assert reg.is_unstable(_PHEMEX) is True, f"still held after {i + 1} sane loads"
    reg.report_load("phemex", previous_count=969, new_count=969)
    assert reg.is_unstable(_PHEMEX) is False


def test_recollapse_during_recovery_resets_the_streak() -> None:
    reg = MarketListStabilityRegistry()
    reg.report_load("phemex", previous_count=969, new_count=7)
    reg.report_load("phemex", previous_count=7, new_count=969)  # sane load 1
    reg.report_load("phemex", previous_count=969, new_count=5)  # flaps again
    for _ in range(STABLE_LOADS_TO_RECOVER - 1):
        reg.report_load("phemex", previous_count=969, new_count=969)
    assert reg.is_unstable(_PHEMEX) is True  # streak restarted at the re-collapse
    reg.report_load("phemex", previous_count=969, new_count=969)
    assert reg.is_unstable(_PHEMEX) is False


def test_venues_are_independent() -> None:
    reg = MarketListStabilityRegistry()
    reg.report_load("phemex", previous_count=969, new_count=7)
    assert reg.is_unstable(Exchange("binance")) is False
    assert reg.is_unstable(_PHEMEX) is True


def test_total_vanish_is_a_collapse() -> None:
    reg = MarketListStabilityRegistry()
    reg.report_load("phemex", previous_count=969, new_count=0)
    assert reg.is_unstable(_PHEMEX) is True
