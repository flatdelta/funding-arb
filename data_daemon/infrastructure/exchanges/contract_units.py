"""Base tokens per contract - the one venue fact two seams both need."""

from __future__ import annotations

from typing import Any


def contract_size(exchange: Any, ccxt_sym: str) -> float:
    """Base tokens per contract for a listed market; 1.0 when unstated."""
    market = (getattr(exchange, "markets", None) or {}).get(ccxt_sym) or {}
    size = market.get("contractSize")
    try:
        value = float(size)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return 1.0
    return value if value > 0 else 1.0
