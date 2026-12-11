"""Tests for the Side enum."""

from __future__ import annotations

from bot.domain.value_objects.side import Side


def test_opposite():
    assert Side.LONG.opposite is Side.SHORT
    assert Side.SHORT.opposite is Side.LONG


def test_opposite_involution():
    for side in Side:
        assert side.opposite.opposite is side


def test_string_values():
    assert Side.LONG.value == "long"
    assert Side.SHORT.value == "short"
    assert str(Side.LONG) == "long"
