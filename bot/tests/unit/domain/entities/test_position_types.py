"""Tests for PositionId, PositionState, ExitReason."""

from __future__ import annotations

import uuid

import pytest

from bot.domain.entities.position_types import (
    ExitReason,
    PositionId,
    PositionState,
)
from bot.domain.errors import InvalidSymbolError


class TestPositionId:
    def test_generate_is_valid_uuid(self):
        pid = PositionId.generate()
        # Must parse back as a UUID
        uuid.UUID(pid.value)

    def test_generate_produces_unique_ids(self):
        ids = {PositionId.generate() for _ in range(50)}
        assert len(ids) == 50

    def test_lowercases_string(self):
        pid = PositionId("ABC-123")
        assert pid.value == "abc-123"

    def test_rejects_empty(self):
        with pytest.raises(InvalidSymbolError):
            PositionId("")
        with pytest.raises(InvalidSymbolError):
            PositionId("   ")

    def test_equality_by_value(self):
        a = PositionId("same-id")
        b = PositionId("same-id")
        assert a == b
        assert hash(a) == hash(b)


class TestPositionState:
    def test_state_values(self):
        assert PositionState.PENDING.value == "pending"
        assert PositionState.OPEN.value == "open"
        assert PositionState.CLOSED.value == "closed"
        assert PositionState.FAILED.value == "failed"


class TestExitReason:
    def test_values_are_stable_strings(self):
        """These string values are persisted in the DB and in events."""
        assert ExitReason.BASIS_DIVERGED.value == "basis_diverged"
        assert ExitReason.SPREAD_DECAYED.value == "spread_decayed"
        assert ExitReason.MANUAL.value == "manual"
