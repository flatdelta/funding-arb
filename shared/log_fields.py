"""Log payloads that must reach the collector as one field."""

from __future__ import annotations

import json
from typing import Any


def one_field(value: Any) -> str:
    """Compact, key-sorted JSON for a log field."""
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)
