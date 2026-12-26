"""Facts the API reads from an engine config file."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import orjson


# The config blocks that carry a taker rate, lowest precedence first. A venue
# listed in both wins from the later one, matching ConfigFeeProvider.
_FEE_BLOCKS = ("dex_taker_fees", "cex_taker_fees")


def read_engine_config(path: Path) -> Mapping[str, object]:
    """The config as a mapping, or {} when it cannot be read as one."""
    try:
        payload = orjson.loads(path.read_bytes())
    except OSError, ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def taker_fees(config: Mapping[str, object]) -> dict[str, float]:
    """``{venue: rate}`` the config names; a venue it omits is absent."""
    rates: dict[str, float] = {}
    for block in _FEE_BLOCKS:
        raw = config.get(block)
        if not isinstance(raw, Mapping):
            continue
        for venue, rate in raw.items():
            # A negative rate is a rebate the friction report has no way to
            # verify, and a non-number is a typo; both are dropped rather than
            # allowed to reduce a cost estimate. Zero is kept: lighter really
            # does charge nothing, and that is a measured fact.
            if isinstance(rate, bool) or not isinstance(rate, (int, float)):
                continue
            if rate < 0:
                continue
            rates[str(venue).strip().lower()] = float(rate)
    return rates
