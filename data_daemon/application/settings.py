"""Daemon configuration loaded from JSON."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import orjson


@dataclass(frozen=True, slots=True)
class DaemonSettings:
    cex_exchanges: tuple[str, ...] = ("binance", "okx")
    dex_exchanges: tuple[str, ...] = ("aster", "lighter", "hyperliquid")

    # Filesystem
    data_dir: str = "data_ccxt/market"
    heartbeat_file: str = "data_ccxt/daemon_heartbeat.json"
    watchlist_file: str = "data_ccxt/market/active_watchlist.json"
    # Funding-rates parquet dataset root (`<dir>/dt=YYYY-MM-DD/*.parquet`) used
    # by the watchlist seeder to compute DEX-CEX funding spreads.
    funding_rates_path: str = "data_ccxt/market/funding_rates"

    # Timing
    check_interval_sec: int = 60
    funding_collect_interval_min: int = 15
    # 60s latest-prices snapshot; 0 disables the loop.
    latest_prices_interval_sec: int = 60
    latest_prices_file: str = "data_ccxt/market/latest_prices.json"
    watchlist_ttl_hours: int = 48
    # The heartbeat is written on its own schedule, not only when a tick
    # finishes, so a phase that runs for minutes no longer reads as a dead
    # process. 30s keeps it well inside the API's 180s staleness threshold even
    # if one write is missed.
    heartbeat_interval_sec: int = 30

    # Enrichment
    depth_range_pct: float = 1.0
    # When True (default), watchlist is auto-seeded by abs(DEX-CEX funding spread)
    # using ``funding_rates_path``. Falls back to legacy CEX-OI ranking when the
    # parquet dataset is empty or missing.
    watchlist_seed_by_funding_spread: bool = True
    watchlist_funding_lookback_hours: int = 6
    watchlist_max_pairs: int = 50

    @classmethod
    def from_json(cls, path: str | Path) -> DaemonSettings:
        raw = orjson.loads(Path(path).read_bytes())
        # Map legacy key names
        if "ccxt_dex_names" in raw and "dex_exchanges" not in raw:
            raw["dex_exchanges"] = raw.pop("ccxt_dex_names")
        # Convert lists to tuples for frozen dataclass
        for key in ("cex_exchanges", "dex_exchanges"):
            if key in raw and isinstance(raw[key], list):
                raw[key] = tuple(raw[key])
        # Drop unknown keys gracefully (forward compat)
        known = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in raw.items() if k in known}
        return cls(**filtered)
