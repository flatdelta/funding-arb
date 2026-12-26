"""SnapshotCache - fragment-set TTL gate + LRU correctness."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from api.funding_view.domain.views import FundingSnapshotView
from api.funding_view.infrastructure.snapshot_cache import SnapshotCache


def _make_view(symbol: str = "X") -> FundingSnapshotView:
    return FundingSnapshotView(
        timestamp=datetime(2026, 5, 1, tzinfo=UTC),
        symbol=symbol,
        exchange="b",
        rate=0.0,
        rate_8h=0.0,
        interval_hours=8,
        predicted_rate=None,
        avg_3d_apr=0.0,
        samples_3d=0,
        avg_rate_8h=0.0,
        first_timestamp=datetime(2026, 5, 1, tzinfo=UTC),
    )


class _FakeClock:
    """Manually-advanced monotonic clock for TTL tests."""

    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _seed_fragment(root: Path, partition: str, name: str) -> None:
    (root / partition).mkdir(exist_ok=True)
    (root / partition / name).write_bytes(b"")


def _patch_rglob_counter(monkeypatch: pytest.MonkeyPatch, root: Path) -> list[int]:
    """Replace ``Path.rglob`` with a counting wrapper that only counts rglobs of the dataset root with
    the parquet pattern.
    """
    real_rglob = Path.rglob
    counter = [0]

    def counting_rglob(self: Path, pattern: str, *args: Any, **kwargs: Any) -> Any:
        if str(self) == str(root) and pattern == "*.parquet":
            counter[0] += 1
        return real_rglob(self, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "rglob", counting_rglob)
    return counter


def test_get_returns_none_when_root_missing(tmp_path: Path) -> None:
    cache = SnapshotCache(tmp_path / "missing")
    key, hit = cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert key is None
    assert hit is None


def test_put_then_get_roundtrips(tmp_path: Path) -> None:
    _seed_fragment(tmp_path, "dt=2026-05-01", "0.parquet")
    cache = SnapshotCache(tmp_path)
    key, hit = cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert key is not None and hit is None
    views = [_make_view("BTC"), _make_view("ETH")]
    cache.put(key, views)
    _, hit2 = cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert hit2 == views


def test_filtered_and_unfiltered_have_distinct_keys(tmp_path: Path) -> None:
    _seed_fragment(tmp_path, "dt=2026-05-01", "0.parquet")
    cache = SnapshotCache(tmp_path)

    key_all, _ = cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    key_btc, _ = cache.get(symbols=["BTC"], exchanges=None, avg_window_hours=72)
    assert key_all is not None and key_btc is not None
    assert key_all != key_btc

    cache.put(key_all, [_make_view("ALL")])
    _, hit_btc = cache.get(symbols=["BTC"], exchanges=None, avg_window_hours=72)
    assert hit_btc is None  # filtered variant must not pick up unfiltered cache


def test_fragments_listed_once_within_ttl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Within the TTL, the fragment-set is reused without an rglob."""
    _seed_fragment(tmp_path, "dt=2026-05-01", "0.parquet")
    clock = _FakeClock(0.0)
    cache = SnapshotCache(tmp_path, fragments_ttl_s=5.0, time_fn=clock)
    rglobs = _patch_rglob_counter(monkeypatch, tmp_path)

    cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert rglobs[0] == 1

    clock.t = 4.9  # still within TTL
    cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert rglobs[0] == 1


def test_fragments_relisted_after_ttl_expires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_fragment(tmp_path, "dt=2026-05-01", "0.parquet")
    clock = _FakeClock(0.0)
    cache = SnapshotCache(tmp_path, fragments_ttl_s=5.0, time_fn=clock)
    rglobs = _patch_rglob_counter(monkeypatch, tmp_path)

    cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert rglobs[0] == 1
    clock.t = 5.1
    cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert rglobs[0] == 2


def test_new_fragment_after_ttl_invalidates_prior_value(tmp_path: Path) -> None:
    partition = "dt=2026-05-01"
    _seed_fragment(tmp_path, partition, "0.parquet")

    clock = _FakeClock(0.0)
    cache = SnapshotCache(tmp_path, fragments_ttl_s=5.0, time_fn=clock)

    key1, hit1 = cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert key1 is not None and hit1 is None
    cache.put(key1, [_make_view("X")])

    _, hit_again = cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert hit_again is not None  # within TTL -> same key -> cached value

    _seed_fragment(tmp_path, partition, "1.parquet")
    clock.t = 6.0  # expire the fragment-set TTL

    key2, hit2 = cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert key2 != key1
    assert hit2 is None


def test_root_appearing_after_first_call_is_picked_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """First call sees a missing root and returns ``(None, None)``."""
    root = tmp_path / "dataset"
    clock = _FakeClock(0.0)
    cache = SnapshotCache(root, fragments_ttl_s=5.0, time_fn=clock)

    key, hit = cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert key is None and hit is None

    root.mkdir()
    _seed_fragment(root, "dt=2026-05-01", "0.parquet")
    # Missing-root path didn't cache anything, so the next call rescans
    # immediately - no need to wait for TTL when the prior result was None.
    key2, _ = cache.get(symbols=None, exchanges=None, avg_window_hours=72)
    assert key2 is not None


# current_id (ETag source)


def test_current_id_returns_none_when_root_missing(tmp_path: Path) -> None:
    cache = SnapshotCache(tmp_path / "missing")
    assert cache.current_id(symbols=None, exchanges=None, avg_window_hours=72) is None


def test_current_id_is_stable_across_calls(tmp_path: Path) -> None:
    _seed_fragment(tmp_path, "dt=2026-05-01", "0.parquet")
    cache = SnapshotCache(tmp_path)
    a = cache.current_id(symbols=None, exchanges=None, avg_window_hours=72)
    b = cache.current_id(symbols=None, exchanges=None, avg_window_hours=72)
    assert a is not None and a == b
    assert len(a) == 16


def test_current_id_changes_with_filters(tmp_path: Path) -> None:
    _seed_fragment(tmp_path, "dt=2026-05-01", "0.parquet")
    cache = SnapshotCache(tmp_path)
    base = cache.current_id(symbols=None, exchanges=None, avg_window_hours=72)
    by_btc = cache.current_id(symbols=["BTCUSDT"], exchanges=None, avg_window_hours=72)
    by_eth = cache.current_id(symbols=["ETHUSDT"], exchanges=None, avg_window_hours=72)
    by_ex = cache.current_id(symbols=None, exchanges=["binance"], avg_window_hours=72)
    by_window = cache.current_id(symbols=None, exchanges=None, avg_window_hours=24)
    assert len({base, by_btc, by_eth, by_ex, by_window}) == 5


def test_current_id_is_filter_order_insensitive(tmp_path: Path) -> None:
    _seed_fragment(tmp_path, "dt=2026-05-01", "0.parquet")
    cache = SnapshotCache(tmp_path)
    a = cache.current_id(symbols=["BTC", "ETH"], exchanges=None, avg_window_hours=72)
    b = cache.current_id(symbols=["ETH", "BTC"], exchanges=None, avg_window_hours=72)
    assert a == b


def test_current_id_changes_when_new_fragment_appears(tmp_path: Path) -> None:
    _seed_fragment(tmp_path, "dt=2026-05-01", "0.parquet")
    clock = _FakeClock(0.0)
    cache = SnapshotCache(tmp_path, fragments_ttl_s=5.0, time_fn=clock)
    before = cache.current_id(symbols=None, exchanges=None, avg_window_hours=72)
    _seed_fragment(tmp_path, "dt=2026-05-01", "1.parquet")
    clock.t = 6.0
    after = cache.current_id(symbols=None, exchanges=None, avg_window_hours=72)
    assert before != after
