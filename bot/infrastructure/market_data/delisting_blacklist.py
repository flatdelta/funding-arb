"""File-backed pending-delistings set - hot-reloadable, per (venue, symbol)."""

from __future__ import annotations

import json
from pathlib import Path

import structlog

from bot.domain.value_objects.symbol import Exchange, Symbol


log = structlog.get_logger("bot.market_data.delisting_blacklist")

DEFAULT_DELISTING_PATH = Path("data_ccxt/market/delisting_symbols.json")


class PendingDelistingsFile:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path if path is not None else DEFAULT_DELISTING_PATH
        self._mtime: float | None = None
        self._by_venue: dict[str, frozenset[str]] = {}
        self._missing_logged = False
        self.maybe_reload()

    def maybe_reload(self) -> None:
        try:
            mtime = self._path.stat().st_mtime
        except OSError:
            if self._by_venue:
                # The file existed and vanished - keep the last known set; an
                # operator deleting the file will also touch a replacement.
                return
            if not self._missing_logged:
                log.info("delisting_blacklist_absent", path=str(self._path))
                self._missing_logged = True
            return
        if mtime == self._mtime:
            return
        try:
            raw = json.loads(self._path.read_text())
            parsed = {
                str(venue).lower(): frozenset(str(sym).upper() for sym in symbols)
                for venue, symbols in raw.items()
                if isinstance(symbols, dict)
            }
        except (OSError, json.JSONDecodeError, AttributeError) as exc:
            log.warning("delisting_blacklist_unparsable", path=str(self._path), error=str(exc)[:200])
            return
        self._by_venue = parsed
        self._mtime = mtime
        log.info(
            "delisting_blacklist_loaded",
            venues=len(parsed),
            symbols=sum(len(s) for s in parsed.values()),
        )

    def blocks(self, symbol: Symbol, exchange: Exchange) -> bool:
        self.maybe_reload()
        return str(symbol).upper() in self._by_venue.get(str(exchange).lower(), frozenset())
