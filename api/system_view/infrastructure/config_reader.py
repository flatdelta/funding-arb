"""Read ``config.live.json`` and project a *whitelisted* subset."""

from __future__ import annotations

import orjson

from api.system_view.domain.views import ConfigSnapshotView
from api.system_view.infrastructure.path_registry import BotConfigPathRegistry


# Public knobs the dashboard is allowed to surface. Anything not in this list
# is dropped silently - no error if it appears.
PUBLIC_KNOB_KEYS: frozenset[str] = frozenset(
    {
        "position_size_usd",
        "leverage",
        "max_positions",
        "min_avg_spread_3d_apr",
        "max_avg_spread_3d_apr",
        "hard_stop_loss_pct",
        "inversion_grace_hours",
        "inversion_min_hold_hours",
        "basis_range_size",
        "basis_range_size_max",
        "margin_pre_liq_threshold",
        "max_margin_ratio",
        # Surfaced for the dashboard's "% of equity" math - the API also reads
        # this independently for the equity_usd computation in trading_view.
        "initial_capital",
        # Per-mode traded venues - lets the dashboard show this bot's actual
        # exchanges instead of the data-daemon's full collection coverage (the
        # /health/daemon heartbeat lists every venue the daemon polls, which is
        # why the live tab was showing all exchanges). DEX + CEX.
        "trading_dex",
        "trading_cex",
    }
)


class ConfigSnapshotReader:
    def __init__(
        self,
        registry: BotConfigPathRegistry,
        whitelist: frozenset[str] = PUBLIC_KNOB_KEYS,
    ) -> None:
        self._registry = registry
        self._whitelist = whitelist

    def read(self, mode: str) -> ConfigSnapshotView:
        path = self._registry.path_for(mode)
        if not path.exists():
            return ConfigSnapshotView(knobs={}, available=False)
        try:
            payload = orjson.loads(path.read_bytes())
        except ValueError, OSError:
            return ConfigSnapshotView(knobs={}, available=False)
        if not isinstance(payload, dict):
            return ConfigSnapshotView(knobs={}, available=False)

        knobs = {k: payload[k] for k in self._whitelist if k in payload}
        return ConfigSnapshotView(knobs=knobs, available=True)
