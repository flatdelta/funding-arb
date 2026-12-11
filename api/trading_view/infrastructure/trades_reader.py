"""Read-only projection over the bot-published ``v_api_trades`` view."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.trading_view.domain.artifact_trades import artifact_sql_filter
from api.trading_view.domain.views import TradeView
from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry, resolve_dex_side


def _coerce_datetime(
    value: Any,
) -> datetime:  # pragma: no cover - SQLite-legacy coercion helper; Postgres returns aware datetimes
    """SQLite returns DateTime columns as strings when accessed through ``text()``."""
    if isinstance(value, datetime):
        return value
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


_LIST_SELECT_BASE = """
SELECT
    id,
    position_id,
    symbol,
    long_exchange,
    short_exchange,
    opened_at,
    closed_at,
    long_entry_price,
    long_exit_price,
    short_entry_price,
    short_exit_price,
    quantity,
    funding_received_usd,
    realized_pnl_usd,
    total_fees_usd,
    close_reason
FROM v_api_trades
WHERE closed_at >= :since
"""


class TradesReader:
    def __init__(
        self,
        registry: BotEngineRegistry,
        dex_venues: DexVenuesRegistry | None = None,
    ) -> None:
        self._registry = registry
        self._dex_venues = dex_venues

    async def list_since(
        self,
        mode: str,
        since: datetime,
        *,
        until: datetime | None = None,
        symbol: str | None = None,
        long_exchange: str | None = None,
        short_exchange: str | None = None,
        close_reason: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[TradeView]:
        clauses = [_LIST_SELECT_BASE, artifact_sql_filter(mode)]
        params: dict[str, object] = {"since": since, "limit": limit, "offset": offset}
        if until is not None:
            # Exclusive, symmetric to the inclusive ``since`` - [since, until).
            clauses.append("AND closed_at < :until")
            params["until"] = until
        if symbol is not None:
            # Substring match - operator types e.g. ``BTC`` and expects all
            # ``BTC*`` symbols. SQLite ``LIKE`` is case-insensitive for ASCII
            # by default, which is fine for our exchange-style ticker set.
            clauses.append("AND symbol LIKE :symbol")
            params["symbol"] = f"%{symbol}%"
        if long_exchange is not None:
            clauses.append("AND long_exchange = :long_exchange")
            params["long_exchange"] = long_exchange
        if short_exchange is not None:
            clauses.append("AND short_exchange = :short_exchange")
            params["short_exchange"] = short_exchange
        if close_reason is not None:
            clauses.append("AND close_reason = :close_reason")
            params["close_reason"] = close_reason
        clauses.append("ORDER BY closed_at DESC, id DESC")
        clauses.append("LIMIT :limit OFFSET :offset")

        stmt = text("\n".join(clauses))
        venues = self._dex_venues.for_mode(mode) if self._dex_venues is not None else None
        sf = self._registry.session_factory_for(mode)
        async with sf() as session:
            result = await session.execute(stmt, params)
            return [_row_to_view(dict(row), venues) for row in result.mappings()]

    async def count_since(
        self,
        mode: str,
        since: datetime,
        *,
        until: datetime | None = None,
        symbol: str | None = None,
        long_exchange: str | None = None,
        short_exchange: str | None = None,
        close_reason: str | None = None,
    ) -> int:
        clauses = ["SELECT COUNT(*) AS n FROM v_api_trades WHERE closed_at >= :since", artifact_sql_filter(mode)]
        params: dict[str, object] = {"since": since}
        if until is not None:
            clauses.append("AND closed_at < :until")
            params["until"] = until
        if symbol is not None:
            clauses.append("AND symbol LIKE :symbol")
            params["symbol"] = f"%{symbol}%"
        if long_exchange is not None:  # pragma: no cover - dashboard filter (live UI use)
            clauses.append("AND long_exchange = :long_exchange")
            params["long_exchange"] = long_exchange
        if short_exchange is not None:  # pragma: no cover - dashboard filter (live UI use)
            clauses.append("AND short_exchange = :short_exchange")
            params["short_exchange"] = short_exchange
        if close_reason is not None:  # pragma: no cover - dashboard filter (live UI use)
            clauses.append("AND close_reason = :close_reason")
            params["close_reason"] = close_reason

        stmt = text("\n".join(clauses))
        sf = self._registry.session_factory_for(mode)
        async with sf() as session:
            result = await session.execute(stmt, params)
            row = result.mappings().first()
            return int(row["n"]) if row is not None else 0

    async def realized_pnl_until(self, mode: str, until: datetime) -> float:
        """Sum ``realized_pnl_usd`` of all trades closed at-or-before ``until``."""
        sf = self._registry.session_factory_for(mode)
        async with sf() as session:
            result = await session.execute(
                # S608: the interpolated clause comes from the in-repo artifact
                # registry (reviewed constants), not user input.
                text(
                    f"SELECT realized_pnl_usd FROM v_api_trades WHERE closed_at <= :until {artifact_sql_filter(mode)}"  # noqa: S608
                ),
                {"until": until},
            )
            return sum(float(str(r[0])) for r in result if r[0] is not None)


def _row_to_view(r: Mapping[str, Any], dex_venues: frozenset[str] | None = None) -> TradeView:
    opened_at = _coerce_datetime(r["opened_at"])
    closed_at = _coerce_datetime(r["closed_at"])
    duration = (closed_at - opened_at).total_seconds() / 3600.0
    realized = float(r["realized_pnl_usd"])
    funding = float(r["funding_received_usd"])
    fees = float(r["total_fees_usd"])
    # Inverse of the PositionClosed identity: realized = basis + funding - fees.
    basis = realized - funding + fees
    return TradeView(
        id=int(r["id"]),
        position_id=r["position_id"],
        symbol=r["symbol"],
        long_exchange=r["long_exchange"],
        short_exchange=r["short_exchange"],
        opened_at=opened_at,
        closed_at=closed_at,
        duration_hours=duration,
        long_entry_price=float(r["long_entry_price"]),
        long_exit_price=float(r["long_exit_price"]),
        short_entry_price=float(r["short_entry_price"]),
        short_exit_price=float(r["short_exit_price"]),
        quantity=float(r["quantity"]),
        funding_received_usd=funding,
        realized_pnl_usd=realized,
        total_fees_usd=fees,
        basis_pnl_usd=basis,
        close_reason=r["close_reason"],
        dex_side=resolve_dex_side(
            long_exchange=r["long_exchange"],
            short_exchange=r["short_exchange"],
            dex_venues=dex_venues,
        ),
    )
