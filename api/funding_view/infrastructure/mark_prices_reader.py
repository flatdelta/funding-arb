"""Current prices for the spreads view, from the daemon's 60 s snapshot."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from api.api_platform.infrastructure.price_snapshot import read_price_snapshot


class MarkPricesReader:
    def __init__(self, path: Path) -> None:
        self._path = path

    def latest(self) -> Mapping[tuple[str, str], float]:
        return {key: point.price for key, point in read_price_snapshot(self._path).items()}
