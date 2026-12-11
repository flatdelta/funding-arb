"""TradingMode - single source of truth for "how real are the orders?" """

from __future__ import annotations

from enum import StrEnum


class TradingMode(StrEnum):
    DRY_RUN = "dry_run"
    TESTNET = "testnet"
    LIVE = "live"

    @property
    def is_dry_run(self) -> bool:
        return self is TradingMode.DRY_RUN

    @property
    def places_real_orders(self) -> bool:
        """True when actual CCXT place_order calls hit an exchange (testnet or live)."""
        return self is not TradingMode.DRY_RUN

    @property
    def uses_real_funds(self) -> bool:
        """True only in LIVE. Testnet uses fake money."""
        return self is TradingMode.LIVE

    @property
    def credential_suffix(self) -> str:
        """Env-var suffix used by the credential loader, e.g.:
        DRY_RUN -> ""      (no credentials loaded)
        TESTNET -> "_TESTNET"
        LIVE    -> ""      (unsuffixed env vars)
        """
        if self is TradingMode.TESTNET:
            return "_TESTNET"
        return ""

    @classmethod
    def from_str(cls, value: str) -> TradingMode:
        """Parse from a config string. Accepts common synonyms."""
        normalized = value.strip().lower()
        aliases = {
            "dry-run": cls.DRY_RUN,
            "dry_run": cls.DRY_RUN,
            "dryrun": cls.DRY_RUN,
            "shadow": cls.DRY_RUN,
            "paper": cls.DRY_RUN,
            "testnet": cls.TESTNET,
            "test": cls.TESTNET,
            "demo": cls.TESTNET,
            "sandbox": cls.TESTNET,
            "live": cls.LIVE,
            "prod": cls.LIVE,
            "production": cls.LIVE,
            "real": cls.LIVE,
        }
        if normalized in aliases:
            return aliases[normalized]
        raise ValueError(f"unknown trading_mode {value!r}; expected one of: {', '.join(m.value for m in cls)}")
