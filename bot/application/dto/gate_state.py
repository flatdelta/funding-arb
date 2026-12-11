"""GateStateSnapshot - payload the bot writes for the dashboard API to read."""

from __future__ import annotations

from shared.json_contracts import (
    GateStateSnapshot,
    HaltSwitchSnapshot,
    KillSwitchSnapshot,
    PreLiqSnapshot,
)


__all__ = [
    "GateStateSnapshot",
    "HaltSwitchSnapshot",
    "KillSwitchSnapshot",
    "PreLiqSnapshot",
]
