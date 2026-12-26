"""Read ``config.live.json`` and project a *whitelisted* subset."""

from __future__ import annotations

import orjson

from api.system_view.domain.views import ConfigSnapshotView
from api.system_view.infrastructure.path_registry import BotConfigPathRegistry


# Public knobs the dashboard is allowed to surface. Anything not in this list
# is dropped silently - no error if it appears.
PUBLIC_KNOB_KEYS: frozenset[str] = frozenset(
    {
        # What it trades with. initial_capital is also the base of the "% of capital" figures.
        "initial_capital",
        "position_size_usd",
        "leverage",
        "max_positions",
        "max_per_exchange",
        "min_free_equity",
        "max_margin_ratio",
        "treasury_funding_amount_usd",
        "treasury_protected_buffer_usd",
        "treasury_idle_protected_buffer_usd",
        # What it takes to open.
        "min_rate_history_hours",
        "min_avg_spread_3d_apr",
        "max_avg_spread_3d_apr",
        "min_live_spread_pct",
        "current_vs_avg_min_ratio",
        "min_rate_stability_3d",
        "max_spread_decay_4h",
        "min_entry_score",
        "breakeven_max_hours",
        "max_basis_deterioration_pct",
        "entry_price_cap_enabled",
        "liquidity_min_depth_ratio",
        "liquidity_min_oi_multiple",
        "liquidity_max_bid_ask_pct",
        "liquidity_refuse_unmeasured",
        "cooldown_same_symbol_sec",
        "basis_range_size",
        "basis_range_size_max",
        # What makes it close.
        "inversion_grace_hours",
        "inversion_min_hold_hours",
        "min_hold_apr_24h",
        "bleeding_min_hold_hours",
        "opp_cost_ratio",
        "opp_cost_min_hold_hours",
        "margin_pre_liq_threshold",
        "hard_stop_loss_pct",
        "max_hold_days",
        # This engine's venues. /health/daemon lists every venue the daemon polls instead.
        "trading_dex",
        "trading_cex",
        "scan_interval_sec",
        "monitor_interval_sec",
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
