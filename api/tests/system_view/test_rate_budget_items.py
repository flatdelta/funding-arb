"""1: the map->list flattening the exporter's shape depends on."""

from __future__ import annotations

from api.system_view.presentation.dtos import _rate_budget_items


class TestRateBudgetItems:
    def test_none_and_empty_stay_none(self) -> None:
        assert _rate_budget_items(None) is None
        assert _rate_budget_items({}) is None

    def test_flattens_sorted_and_skips_malformed_blocks(self) -> None:
        items = _rate_budget_items(
            {
                "gate": {"used": 1.0, "limit": 200.0, "pct": 0.5, "at": "t"},
                "binance": {"used": 5.0, "limit": 2400.0, "pct": 0.2, "at": "t"},
                "broken": {"pct": 1.0},  # no used/limit -> dropped, not zeroed
            }
        )
        assert items is not None
        assert [i.venue for i in items] == ["binance", "gate"]
        assert items[0].pct == 0.2

    def test_all_malformed_collapses_to_none(self) -> None:
        assert _rate_budget_items({"broken": {"pct": 1.0}}) is None
