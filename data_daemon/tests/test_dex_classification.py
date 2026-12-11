"""The daemon's DEX classification must not drift from the venue registry."""

from __future__ import annotations

from data_daemon.application.collect_liquidity import _DAEMON_ONLY_DEX, _DEX_NAMES
from shared.venues import VENUES


def test_dex_names_covers_every_trading_dex() -> None:
    trading_dex = {name for name, d in VENUES.items() if d.is_dex}
    assert trading_dex <= _DEX_NAMES, (
        f"daemon DEX set must cover every trading DEX (shared.venues); missing: {trading_dex - _DEX_NAMES}"
    )


def test_daemon_only_dex_are_included_and_not_in_venues() -> None:
    # paradex et al. are collected by the daemon but have no bot profile / VENUES
    # row, so they're legitimately daemon-only additions.
    assert _DAEMON_ONLY_DEX <= _DEX_NAMES
    assert _DAEMON_ONLY_DEX.isdisjoint(VENUES.keys())
