from __future__ import annotations

from datetime import UTC, datetime, timedelta

from guardian.domain.churn import OpenLegFill, detect_churn


NOW = datetime(2026, 8, 9, 15, 40, tzinfo=UTC)


def _fill(minute: int, pid: str, state: str | None = None, symbol: str = "ZBTUSDT") -> OpenLegFill:
    return OpenLegFill(
        symbol=symbol, position_id=pid, created_at=NOW - timedelta(minutes=minute), position_state=state
    )


def test_repeated_one_leg_fills_raise_churn() -> None:
    fills = [_fill(30, "a"), _fill(20, "b", "failed"), _fill(10, "c")]
    (finding,) = detect_churn(fills, now=NOW, window=timedelta(hours=1), threshold=3)
    assert finding.key == "churn:*:ZBTUSDT"
    assert finding.actual == 3
    assert "3 one-leg fills" in finding.detail and "60 min" in finding.detail


def test_settled_positions_are_trades_not_churn() -> None:
    fills = [_fill(30, "a", "open"), _fill(20, "b", "closed"), _fill(10, "c", "pending"), _fill(5, "d")]
    assert detect_churn(fills, now=NOW, window=timedelta(hours=1), threshold=2) == []


def test_window_edges_and_future_rows() -> None:
    fills = [_fill(61, "old"), _fill(-1, "future"), _fill(59, "a"), _fill(1, "b")]
    (finding,) = detect_churn(fills, now=NOW, window=timedelta(hours=1), threshold=2)
    assert finding.actual == 2


def test_both_legs_of_one_attempt_count_once() -> None:
    fills = [_fill(10, "a"), _fill(10, "a"), _fill(5, "b")]
    assert detect_churn(fills, now=NOW, window=timedelta(hours=1), threshold=3) == []


def test_symbols_are_independent_and_sorted() -> None:
    fills = [
        _fill(1, "a", symbol="B"),
        _fill(2, "b", symbol="B"),
        _fill(3, "c", symbol="A"),
        _fill(4, "d", symbol="A"),
    ]
    findings = detect_churn(fills, now=NOW, window=timedelta(hours=1), threshold=2)
    assert [f.symbol for f in findings] == ["A", "B"]
