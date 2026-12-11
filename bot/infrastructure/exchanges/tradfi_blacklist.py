"""TradFi-perps blacklist - one venue-agnostic, hot-reloadable symbol set."""

from __future__ import annotations

import json
from pathlib import Path

import structlog


log = structlog.get_logger("bot.exchanges.tradfi_blacklist")

DEFAULT_TRADFI_SYMBOLS: frozenset[str] = frozenset(
    {
        # Equities
        "AAPLUSDT",
        "AMDUSDT",
        "AMZNUSDT",
        "ASMLUSDT",
        "BMNRUSDT",
        "COINUSDT",
        "CRCLUSDT",
        "CRWVUSDT",
        "GMEUSDT",
        "GOOGLUSDT",
        "HANMIUSDT",
        "HOODUSDT",
        "HYUNDAIUSDT",
        "HYUNDAIUSDUSDT",
        "INTCUSDT",
        "METAUSDT",
        "MRVLUSDT",
        "MSFTUSDT",
        "MSTRUSDT",
        "MUUSDT",
        "NVDAUSDT",
        "ORCLUSDT",
        "PLTRUSDT",
        "PYPLUSDT",
        "SAMSUNGUSDT",
        "SAMSUNGUSDUSDT",
        "SKHYNIXUSDT",
        "SKHYNIXUSDUSDT",
        "SKYAIUSDT",
        "SNDKUSDT",
        "SPACEXUSDT",
        "SQUSDT",
        "TSLAUSDT",
        "TSMUSDT",
        # ETFs / indices / thematic baskets
        "BOTZUSDT",
        "DIAUSDT",
        "EWYUSDT",
        "IWMUSDT",
        "MAGSUSDT",
        "QQQUSDT",
        "ROBOUSDT",
        "SOXXUSDT",
        "SPXUSDT",
        "SPYUSDT",
        "URAUSDT",
        "EEMUSDT",
        "EWZUSDT",
        "GDXUSDT",
        "GLDUSDT",
        "IBITUSDT",
        "SMHUSDT",
        "TLTUSDT",
        "USOUSDT",
        "UVXYUSDT",
        "VIXUSDT",
        "VOOUSDT",
        "XBIUSDT",
        "XLEUSDT",
        "XLFUSDT",
        "XLKUSDT",
        "SOXLUSDT",
        "SOXSUSDT",
        "SQQQUSDT",
        "TQQQUSDT",
        # FX
        "AUDUSDUSDT",
        "EURUSDUSDT",
        "GBPUSDUSDT",
        "NZDUSDUSDT",
        "USDCADUSDT",
        "USDCHFUSDT",
        "USDJPYUSDT",
        "USDKRWUSDT",
        # Commodities / metals / energy
        "BRENTOILUSDT",
        "COPPERUSDT",
        "NATGASUSDT",
        "PAXGUSDT",
        "WHEATUSDT",
        "WTIUSDT",
        "XAGUSDT",
        "XAUUSDT",
        "XCUUSDT",
        "XPDUSDT",
        "XPTUSDT",
    }
)

# Canonical file location - inside the mounted data dir so it survives image
# rebuilds and is editable on the host without a restart.
DEFAULT_TRADFI_PATH = Path("data_ccxt/market/tradfi_symbols.json")


class TradfiBlacklist:
    """In-memory TradFi symbol set, reloaded from a JSON file on demand."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path if path is not None else DEFAULT_TRADFI_PATH
        self._symbols: frozenset[str] = DEFAULT_TRADFI_SYMBOLS
        self._mtime: float | None = None
        self._seed_if_absent()
        self.maybe_reload()

    def _seed_if_absent(self) -> None:
        """Write the default set to the file if it doesn't exist yet, so an operator always has a file
        to edit. Never overwrites an existing file.
        """
        if self._path.exists():
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(sorted(DEFAULT_TRADFI_SYMBOLS), indent=2) + "\n")
            log.info("tradfi_blacklist_seeded", path=str(self._path), count=len(DEFAULT_TRADFI_SYMBOLS))
        except OSError as exc:  # pragma: no cover - filesystem-permission guard
            log.warning("tradfi_blacklist_seed_failed", path=str(self._path), error=str(exc))

    def maybe_reload(self) -> None:
        """Re-read the file if its mtime changed since the last load. On a missing or unparsable file,
        keep the current in-memory set (fail-safe) and log - the gate must never crash on a bad
        edit.
        """
        try:
            mtime = self._path.stat().st_mtime
        except OSError:
            return  # file gone - keep current set
        if mtime == self._mtime:
            return
        try:
            raw = json.loads(self._path.read_text())
        except (OSError, ValueError) as exc:
            log.warning("tradfi_blacklist_reload_failed", path=str(self._path), error=str(exc))
            return
        if not isinstance(raw, list):
            log.warning("tradfi_blacklist_bad_shape", path=str(self._path))
            return
        self._symbols = frozenset(str(s).strip().upper() for s in raw if str(s).strip())
        self._mtime = mtime
        log.info("tradfi_blacklist_loaded", path=str(self._path), count=len(self._symbols))

    def current(self) -> frozenset[str]:
        return self._symbols

    def __contains__(self, symbol: str) -> bool:
        return symbol in self._symbols


# Module-level singleton used by the symbol-filter loader and the bt config
# builder so both share one source of truth. Tests construct their own
# instances with a temp path.
_DEFAULT_INSTANCE: TradfiBlacklist | None = None


def default_tradfi_blacklist() -> TradfiBlacklist:
    """Lazily-constructed process-wide TradfiBlacklist (reads/seeds the default file on first use)."""
    global _DEFAULT_INSTANCE
    if _DEFAULT_INSTANCE is None:
        _DEFAULT_INSTANCE = TradfiBlacklist()
    return _DEFAULT_INSTANCE
