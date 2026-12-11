"""Pure equity/percentage math for trading_view (hard review #9)."""

from __future__ import annotations

from datetime import UTC, datetime


def compute_equity(*, initial_capital: float | None, realized_pnl_until: float) -> float | None:
    """Return capital base at the anchor - ``None`` propagates an unknown base."""
    if initial_capital is None:
        return None
    return initial_capital + realized_pnl_until


def safe_pct(numerator: float, denominator: float | None) -> float | None:
    """Helper for ``*_pct`` fields - guards against ``None`` and zero equity."""
    if denominator is None or denominator == 0:
        return None
    return numerator / denominator * 100.0


def utc_now() -> datetime:
    """Indirection point so tests can stub time without monkey-patching ``datetime``."""
    return datetime.now(UTC)
