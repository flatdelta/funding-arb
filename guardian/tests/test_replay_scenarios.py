"""Recorded account snapshots replayed through the guardian's diff."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from guardian.application.replay import load_fixture, missing_expectations, replay
from guardian.domain.exposure import FindingKind


SCENARIOS = Path(__file__).parent / "fixtures" / "scenarios"
FIXTURES = sorted(SCENARIOS.glob("*.json"))


def test_scenarios_on_file() -> None:
    assert [p.stem for p in FIXTURES] == [
        "close_retry_sign_flip",
        "naked_leg_after_reject",
        "one_leg_fill_churn",
        "untracked_hedged_pair",
    ]


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_every_scenario_raises_its_expected_findings(path: Path) -> None:
    fixture = load_fixture(path)
    findings = replay(fixture)
    assert findings, f"{fixture.name}: nothing raised"
    assert missing_expectations(fixture, findings) == []


def test_naked_leg_is_sized_and_priced() -> None:
    findings = replay(load_fixture(SCENARIOS / "naked_leg_after_reject.json"))
    naked = next(f for f in findings if f.kind is FindingKind.NAKED)
    assert naked.actual == Decimal("4.53")
    assert naked.notional_usd is not None and Decimal(990) < naked.notional_usd < Decimal(1000)


def test_sign_flip_reports_the_mismatch_and_the_missing_leg() -> None:
    findings = replay(load_fixture(SCENARIOS / "close_retry_sign_flip.json"))
    by_kind = {f.kind: f for f in findings}
    assert by_kind[FindingKind.QTY_MISMATCH].expected == Decimal(5413)
    assert by_kind[FindingKind.QTY_MISMATCH].actual == Decimal(-27065)
    assert by_kind[FindingKind.LEG_MISSING].venue == "binance"
    assert by_kind[FindingKind.NAKED].actual == Decimal(-27065)


def test_hedged_pair_without_a_book_row_is_untracked_but_not_naked() -> None:
    findings = replay(load_fixture(SCENARIOS / "untracked_hedged_pair.json"))
    assert {f.kind for f in findings} == {FindingKind.UNTRACKED}
    assert sorted(str(f.venue) for f in findings) == ["aster", "binance"]


def test_churn_counts_only_the_trailing_hour() -> None:
    (churn,) = replay(load_fixture(SCENARIOS / "one_leg_fill_churn.json"))
    assert churn.kind is FindingKind.CHURN and churn.actual == Decimal(12)


def test_fixture_loader_defaults(tmp_path: Path) -> None:
    p = tmp_path / "min.json"
    p.write_text('{"now": "2026-01-01T00:00:00", "reads": [{"venue": "a"}]}')
    fx = load_fixture(p)
    assert fx.name == "min" and fx.now.tzinfo is not None and fx.book.ok and fx.fills == () and fx.expect == ()
    assert replay(fx) == []
