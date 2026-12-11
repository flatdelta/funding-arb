"""Type aliases used by the DI container."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, NewType


# A dict mapping Exchange -> ExchangeGateway, provided at APP scope.
GatewayRegistry = NewType("GatewayRegistry", dict)

# A callable that creates a fresh UnitOfWork (REQUEST-scoped session).
UowFactory = Callable[[], Any]

# Per-venue price cap (bps) for IOC entry legs - Exchange -> Decimal. Empty
# when the feature is off (the provider turns that into None for the use case).
EntryPriceCaps = NewType("EntryPriceCaps", dict)
