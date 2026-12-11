from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from api.system_view.infrastructure.freshness_calculator import FreshnessCalculator


def _touch(path: Path, when: datetime) -> None:
    path.write_text("data")
    epoch = when.timestamp()
    os.utime(path, (epoch, epoch))


def test_ok_when_fresh(tmp_path: Path) -> None:
    p = tmp_path / "funding.csv"
    _touch(p, datetime.now(UTC))
    calc = FreshnessCalculator({"funding": p}, {"funding": 60})
    [r] = calc.evaluate()
    assert r.status == "ok"
    assert r.source == "funding"
    assert r.age_seconds is not None
    assert r.age_seconds < 60


def test_degraded_when_stale(tmp_path: Path) -> None:
    p = tmp_path / "funding.csv"
    _touch(p, datetime.now(UTC) - timedelta(seconds=300))
    calc = FreshnessCalculator({"funding": p}, {"funding": 60})
    [r] = calc.evaluate()
    assert r.status == "degraded"


def test_missing_when_file_absent(tmp_path: Path) -> None:
    calc = FreshnessCalculator({"funding": tmp_path / "nope.csv"}, {"funding": 60})
    [r] = calc.evaluate()
    assert r.status == "missing"
    assert r.age_seconds is None


def test_per_source_thresholds_independent(tmp_path: Path) -> None:
    f_path = tmp_path / "f.csv"
    liq_path = tmp_path / "l.csv"
    fixed = datetime.now(UTC) - timedelta(seconds=120)
    _touch(f_path, fixed)
    _touch(liq_path, fixed)

    calc = FreshnessCalculator(
        {"funding": f_path, "liquidity": liq_path},
        {"funding": 60, "liquidity": 600},
    )
    by_source = {r.source: r for r in calc.evaluate()}
    assert by_source["funding"].status == "degraded"
    assert by_source["liquidity"].status == "ok"


def test_evaluation_order_matches_input(tmp_path: Path) -> None:
    """Iteration order is preserved so consumers can rely on stable layout."""
    paths = {
        "prices": tmp_path / "p.csv",
        "funding": tmp_path / "f.csv",
        "liquidity": tmp_path / "l.csv",
    }
    for p in paths.values():
        _touch(p, datetime.now(UTC))
    calc = FreshnessCalculator(paths)
    reports = calc.evaluate()
    assert [r.source for r in reports] == ["prices", "funding", "liquidity"]
    # touch() above can ride the same FS clock - make sure age_seconds is non-negative
    assert all(r.age_seconds is not None and r.age_seconds >= 0 for r in reports)
    time.sleep(0)  # silence unused-import for linters
