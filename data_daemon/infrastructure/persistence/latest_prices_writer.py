"""Atomic JSON writer for the 60s latest-prices snapshot."""

from __future__ import annotations

import json
from pathlib import Path

from shared.json_contracts import LatestPricesSnapshot, latest_prices_to_payload


class JsonLatestPricesWriter:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def write(self, snapshot: LatestPricesSnapshot) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(latest_prices_to_payload(snapshot), separators=(",", ":")))
        tmp.replace(self._path)
