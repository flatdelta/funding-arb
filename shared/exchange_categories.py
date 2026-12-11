"""Cross-process integration boundary: which exchanges are DEXes vs CEXes."""

from __future__ import annotations

from typing import Final

from shared.venues import VENUES


# Lower-cased names of every venue treated as a DEX, derived from the registry.
DEX_VENUES: Final[frozenset[str]] = frozenset(name for name, descriptor in VENUES.items() if descriptor.is_dex)
