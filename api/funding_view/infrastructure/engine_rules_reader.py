"""The engine's fees and history rule, from the config file it runs on."""

from __future__ import annotations

from pathlib import Path

from api.api_platform.infrastructure.engine_config import read_engine_config, taker_fees
from api.funding_view.application.ports import EngineRules


class EngineRulesReader:
    """Reads the file on every call: it is a few kilobytes, and an edited config shows up without a
    restart.
    """

    def __init__(self, path: Path | None) -> None:
        self._path = path

    def current(self) -> EngineRules:
        if self._path is None:
            return EngineRules()
        config = read_engine_config(self._path)
        hours = config.get("min_rate_history_hours")
        known = isinstance(hours, (int, float)) and not isinstance(hours, bool)
        return EngineRules(
            taker_fees=taker_fees(config),
            min_rate_history_hours=float(hours) if known else None,  # type: ignore[arg-type]
        )
