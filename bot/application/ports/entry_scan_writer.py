"""EntryScanWriter port: publishes what the last scan for entries found."""

from __future__ import annotations

from typing import Protocol

from shared.json_contracts import EntryScanSnapshot


class EntryScanWriter(Protocol):
    def write(self, snapshot: EntryScanSnapshot) -> None: ...
