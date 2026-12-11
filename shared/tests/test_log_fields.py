"""shared.log_fields - one field, not one per leaf."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

from shared.log_fields import one_field


class TestOneField:
    def test_nested_mapping_becomes_a_single_string(self):
        payload = {"aster/binance": {"tradable": 388, "passed": 0}}

        encoded = one_field(payload)

        assert isinstance(encoded, str)
        assert json.loads(encoded) == payload

    def test_keys_are_sorted_so_two_identical_scans_render_identically(self):
        assert one_field({"b": 1, "a": 2}) == one_field({"a": 2, "b": 1}) == '{"a":2,"b":1}'

    def test_separators_are_compact(self):
        # A space per separator is ~2KB per scan line on the live venue list.
        assert one_field({"a": 1, "b": 2}) == '{"a":1,"b":2}'

    def test_unserialisable_values_stringify_instead_of_raising(self):
        # An exception here would cost the very line it was meant to preserve.
        encoded = one_field({"d": Decimal("1.5"), "t": datetime(2026, 8, 15, tzinfo=UTC)})

        decoded = json.loads(encoded)
        assert decoded["d"] == "1.5"
        assert decoded["t"].startswith("2026-08-15")
