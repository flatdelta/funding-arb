"""Funding damper - a candidate whose SIGNAL keeps failing stops asking for money."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from bot.application.services.tick_orchestrator import TickOrchestrator


def _bare() -> TickOrchestrator:
    obj = TickOrchestrator.__new__(TickOrchestrator)
    obj._signal_refusals = {}
    return obj


NOW = datetime(2026, 8, 7, 8, 0, tzinfo=UTC)

ACE_PHEMEX = ("ACEUSDT", "phemex", "aster")
ACE_GATE = ("ACEUSDT", "aster", "gate")


def test_two_recent_signal_refusals_damp_that_candidate() -> None:
    orch = _bare()
    orch._note_signal_refusal(ACE_PHEMEX, "score_too_low", NOW - timedelta(minutes=10))
    assert not orch._funding_damped(ACE_PHEMEX, NOW)  # one is not a pattern
    orch._note_signal_refusal(ACE_PHEMEX, "score_too_low", NOW - timedelta(minutes=5))
    assert orch._funding_damped(ACE_PHEMEX, NOW)


def test_refusals_on_one_pair_never_damp_another_pair() -> None:
    orch = _bare()
    for _ in range(74):
        orch._note_signal_refusal(ACE_PHEMEX, "score_too_low", NOW - timedelta(minutes=3))

    assert orch._funding_damped(ACE_PHEMEX, NOW)  # that pair is genuinely dead
    assert not orch._funding_damped(ACE_GATE, NOW)  # this one never refused - must still get funded


def test_money_curable_refusals_never_damp() -> None:
    orch = _bare()
    for _ in range(5):
        orch._note_signal_refusal(ACE_GATE, "margin_insufficient", NOW)
        orch._note_signal_refusal(ACE_GATE, "exchange_unavailable", NOW)
    assert not orch._funding_damped(ACE_GATE, NOW)


def test_refusals_age_out_of_the_window() -> None:
    orch = _bare()
    orch._note_signal_refusal(ACE_GATE, "spread_too_shallow", NOW - timedelta(hours=2))
    orch._note_signal_refusal(ACE_GATE, "spread_too_shallow", NOW - timedelta(hours=2))
    assert not orch._funding_damped(ACE_GATE, NOW)
    orch._note_signal_refusal(ACE_GATE, "volatility_too_high", NOW)
    assert orch._signal_refusals[ACE_GATE] == [NOW]


def test_direction_matters_long_short_is_not_short_long() -> None:
    """asterxgate and gatexaster are opposite trades with opposite legs - the scanner ranks them
    separately and so must the damper.
    """
    orch = _bare()
    for _ in range(3):
        orch._note_signal_refusal(("ACEUSDT", "aster", "gate"), "score_too_low", NOW)
    assert orch._funding_damped(("ACEUSDT", "aster", "gate"), NOW)
    assert not orch._funding_damped(("ACEUSDT", "gate", "aster"), NOW)


def test_damper_is_per_symbol_too() -> None:
    orch = _bare()
    for _ in range(3):
        orch._note_signal_refusal(("AUSDT", "aster", "gate"), "score_too_low", NOW)
    assert orch._funding_damped(("AUSDT", "aster", "gate"), NOW)
    assert not orch._funding_damped(("BUSDT", "aster", "gate"), NOW)


def test_candidate_key_reads_the_pair_off_the_opportunity() -> None:
    """The key the live path builds must match the tuples above - a (symbol, long, short) triple."""
    from decimal import Decimal

    from bot.domain.entities.opportunity import ScoredOpportunity
    from bot.domain.value_objects.money import Money
    from bot.domain.value_objects.percentages import Ratio
    from bot.domain.value_objects.symbol import Exchange, ExchangeKind, ExchangePair
    from bot.tests.unit.domain.entities._builders import make_pair_stats

    opp = ScoredOpportunity(
        stats=make_pair_stats(
            symbol="ACEUSDT",
            pair=ExchangePair(
                long_exchange=Exchange("aster"),
                short_exchange=Exchange("gate"),
                dex_side=ExchangeKind.DEX,
            ),
        ),
        score=Ratio.from_fraction("0.8"),
        persistence_score=Ratio.from_fraction("0.9"),
        breakeven_score=Ratio.from_fraction("0.7"),
        magnitude_score=Ratio.from_fraction("0.6"),
        streak_score=Ratio.from_fraction("0.5"),
        entry_penalty=Ratio.zero(),
        breakeven_hours=Decimal(12),
        expected_daily_funding=Money.usd("1"),
    )

    assert TickOrchestrator._candidate_key(opp) == ACE_GATE


def _cooling() -> TickOrchestrator:
    obj = TickOrchestrator.__new__(TickOrchestrator)
    obj._open_rejected_until = {}
    obj._open_rejected_count = {}
    obj._leg_venue_rejected_until = {}
    obj._leg_venue_rejected_count = {}
    return obj


def test_a_venue_refusal_puts_that_candidate_on_cooldown() -> None:
    orch = _cooling()
    orch._note_leg_rejection(ACE_PHEMEX, NOW)
    assert orch._leg_rejection_cooling(ACE_PHEMEX, NOW + timedelta(minutes=30)) is True


def test_the_cooldown_expires_on_venue_timescales_not_tick_ones() -> None:
    orch = _cooling()
    orch._note_leg_rejection(ACE_PHEMEX, NOW)
    assert orch._leg_rejection_cooling(ACE_PHEMEX, NOW + timedelta(minutes=2)) is True
    assert orch._leg_rejection_cooling(ACE_PHEMEX, NOW + timedelta(hours=1, seconds=1)) is False


def test_a_refusal_on_one_venue_pair_leaves_the_other_tradable() -> None:
    """An open-interest cap is a property of one venue's book."""
    orch = _cooling()
    orch._note_leg_rejection(ACE_PHEMEX, NOW)
    assert orch._leg_rejection_cooling(ACE_GATE, NOW) is False


def test_an_untouched_candidate_never_cools() -> None:
    assert _cooling()._leg_rejection_cooling(ACE_GATE, NOW) is False


def test_the_cooldown_escalates_with_repeated_refusals() -> None:
    orch = _cooling()
    orch._open_rejected_count = {}
    t = NOW
    for expected_hours in (1, 1, 6, 24, 24):
        orch._note_leg_rejection(ACE_PHEMEX, t)
        just_inside = t + timedelta(hours=expected_hours) - timedelta(minutes=1)
        just_outside = t + timedelta(hours=expected_hours) + timedelta(minutes=1)
        assert orch._leg_rejection_cooling(ACE_PHEMEX, just_inside) is True
        assert orch._leg_rejection_cooling(ACE_PHEMEX, just_outside) is False
        t = just_outside


def test_a_successful_open_resets_the_backoff() -> None:
    orch = _cooling()
    orch._open_rejected_count = {}
    orch._note_leg_rejection(ACE_PHEMEX, NOW)
    orch._note_leg_rejection(ACE_PHEMEX, NOW)
    orch._note_leg_rejection(ACE_PHEMEX, NOW)  # would be 6h next

    orch._clear_leg_rejections(ACE_PHEMEX)

    assert orch._leg_rejection_cooling(ACE_PHEMEX, NOW) is False
    orch._note_leg_rejection(ACE_PHEMEX, NOW)
    assert orch._leg_rejection_cooling(ACE_PHEMEX, NOW + timedelta(hours=1, minutes=1)) is False
