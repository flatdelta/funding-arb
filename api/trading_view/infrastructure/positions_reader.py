"""Read-only projection over the bot-published ``v_api_*`` views."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.api_platform.infrastructure.price_snapshot import PricePoint
from api.trading_view.domain.views import OpenPositionView
from api.trading_view.infrastructure.dex_venues import DexVenuesRegistry, resolve_dex_side
from api.trading_view.infrastructure.latest_funding_reader import (
    LatestFundingReader,
    lookup_interval,
    next_funding_at,
)
from api.trading_view.infrastructure.latest_liquidity_reader import (
    LatestLiquidityReader,
    LiquidityPoint,
    lookup_liquidity,
    mark_suspect,
)
from api.trading_view.infrastructure.latest_prices_reader import (
    LatestPricesReader,
    compute_unrealized_basis,
    lookup_price,
    lookup_price_updated_at,
)
from shared.position_pnl import basis_leg_pnl


def _coerce_datetime_optional(value: Any) -> datetime | None:  # pragma: no cover - SQLite legacy datetime rehydration
    """SQLite over ``text()`` returns DateTime columns as strings; rehydrate."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


_POSITION_COLUMNS = """
        id,
        symbol,
        state,
        long_exchange,
        short_exchange,
        dex_side_kind,
        opened_at,
        long_leg_quantity,
        long_leg_price,
        short_leg_quantity,
        short_leg_price,
        long_leg_reference_price,
        short_leg_reference_price,
        funding_received_usd,
        fees_paid_usd
"""


_OPEN_SELECT = text(
    f"""
    SELECT {_POSITION_COLUMNS}
    FROM v_api_positions
    WHERE state IN ('open', 'pending', 'unknown')
    ORDER BY opened_at DESC NULLS LAST, id ASC
    """  # noqa: S608 - column list is a hardcoded module constant, not user input
)


_BY_ID_SELECT = text(
    f"""
    SELECT {_POSITION_COLUMNS}
    FROM v_api_positions
    WHERE id = :id
    """  # noqa: S608 - column list is a hardcoded module constant, not user input
)


# Per-leg maker capture for OPEN orders only - sums fills bucketed by
# `leg_role`. Positions return up to two rows here: one with leg_role
# `open_long` and one with `open_short`.
_FILLS_BY_POSITION_LEG = text(
    """
    SELECT
        o.position_id,
        o.leg_role,
        COALESCE(SUM(f.qty::numeric) FILTER (WHERE f.is_maker IS TRUE), 0)  AS maker_qty,
        COALESCE(SUM(f.qty::numeric) FILTER (WHERE f.is_maker IS FALSE), 0) AS taker_qty
    FROM v_api_orders o
    JOIN v_api_order_fills f ON f.order_id = o.id
    WHERE o.position_id = ANY(:position_ids)
      AND o.leg_role IN ('open_long', 'open_short')
    GROUP BY o.position_id, o.leg_role
    """
)


class PositionsReader:
    def __init__(
        self,
        registry: BotEngineRegistry,
        dex_venues: DexVenuesRegistry | None = None,
        latest_prices: LatestPricesReader | None = None,
        latest_funding: LatestFundingReader | None = None,
        latest_liquidity: LatestLiquidityReader | None = None,
    ) -> None:
        self._registry = registry
        self._dex_venues = dex_venues
        self._latest_prices = latest_prices
        self._latest_funding = latest_funding
        self._latest_liquidity = latest_liquidity

    async def list_open(self, mode: str) -> list[OpenPositionView]:
        sf = self._registry.session_factory_for(mode)
        venues = self._dex_venues.for_mode(mode) if self._dex_venues is not None else None
        prices = self._latest_prices.latest() if self._latest_prices is not None else {}
        intervals = self._latest_funding.latest() if self._latest_funding is not None else {}
        books = self._latest_liquidity.latest() if self._latest_liquidity is not None else {}
        now = datetime.now(UTC)
        async with sf() as session:
            result = await session.execute(_OPEN_SELECT)
            rows = [dict(row) for row in result.mappings()]
            captures = await _maker_captures_for(session, [r["id"] for r in rows])
            return [_row_to_view(r, venues, prices, intervals, now, captures, books) for r in rows]

    async def get_by_id(self, mode: str, position_id: str) -> OpenPositionView | None:
        sf = self._registry.session_factory_for(mode)
        venues = self._dex_venues.for_mode(mode) if self._dex_venues is not None else None
        prices = self._latest_prices.latest() if self._latest_prices is not None else {}
        intervals = self._latest_funding.latest() if self._latest_funding is not None else {}
        books = self._latest_liquidity.latest() if self._latest_liquidity is not None else {}
        now = datetime.now(UTC)
        async with sf() as session:
            result = await session.execute(_BY_ID_SELECT, {"id": position_id})
            row = result.mappings().first()
            if row is None:
                return None
            captures = await _maker_captures_for(session, [row["id"]])
            return _row_to_view(dict(row), venues, prices, intervals, now, captures, books)


async def _maker_captures_for(
    session: Any,
    position_ids: list[str],
) -> Mapping[tuple[str, str], float | None]:
    """Maker capture pct per (position_id, leg_role) for the supplied ids."""
    if not position_ids:
        return {}
    result = await session.execute(_FILLS_BY_POSITION_LEG, {"position_ids": position_ids})
    out: dict[tuple[str, str], float | None] = {}
    for row in result.mappings():
        maker = float(row["maker_qty"] or 0)
        taker = float(row["taker_qty"] or 0)
        total = maker + taker
        out[(row["position_id"], row["leg_role"])] = (maker / total) if total > 0 else None
    return out


def _row_to_view(
    r: Mapping[str, Any],
    dex_venues: frozenset[str] | None,
    latest_prices: Mapping[tuple[str, str], PricePoint],
    latest_intervals: Mapping[tuple[str, str], int],
    now: datetime,
    captures: Mapping[tuple[str, str], float | None],
    books: Mapping[tuple[str, str], LiquidityPoint],
) -> OpenPositionView:
    long_ref = _to_float(r["long_leg_reference_price"])
    short_ref = _to_float(r["short_leg_reference_price"])
    long_qty = _to_float(r["long_leg_quantity"])
    short_qty = _to_float(r["short_leg_quantity"])
    long_leg_price = _to_float(r["long_leg_price"])
    short_leg_price = _to_float(r["short_leg_price"])
    long_curr = lookup_price(latest_prices, r["long_exchange"], r["symbol"])
    short_curr = lookup_price(latest_prices, r["short_exchange"], r["symbol"])
    long_price_ts = lookup_price_updated_at(latest_prices, r["long_exchange"], r["symbol"])
    short_price_ts = lookup_price_updated_at(latest_prices, r["short_exchange"], r["symbol"])
    long_leg_pnl, short_leg_pnl = _leg_pnls(
        long_leg_price=long_leg_price,
        short_leg_price=short_leg_price,
        long_quantity=long_qty,
        short_quantity=short_qty,
        long_current=long_curr,
        short_current=short_curr,
    )
    long_interval = lookup_interval(latest_intervals, r["long_exchange"], r["symbol"])
    short_interval = lookup_interval(latest_intervals, r["short_exchange"], r["symbol"])
    long_book = lookup_liquidity(books, r["long_exchange"], r["symbol"])
    short_book = lookup_liquidity(books, r["short_exchange"], r["symbol"])
    long_suspect, long_reason = mark_suspect(long_book)
    short_suspect, short_reason = mark_suspect(short_book)
    return OpenPositionView(
        id=r["id"],
        symbol=r["symbol"],
        state=r["state"],
        long_exchange=r["long_exchange"],
        short_exchange=r["short_exchange"],
        dex_side=resolve_dex_side(
            long_exchange=r["long_exchange"],
            short_exchange=r["short_exchange"],
            dex_venues=dex_venues,
        ),
        opened_at=_coerce_datetime_optional(r["opened_at"]),
        long_leg_quantity=long_qty,
        long_leg_price=long_leg_price,
        short_leg_quantity=short_qty,
        short_leg_price=short_leg_price,
        long_reference_price=long_ref,
        short_reference_price=short_ref,
        long_current_price=long_curr,
        short_current_price=short_curr,
        long_price_updated_at=long_price_ts,
        short_price_updated_at=short_price_ts,
        long_leg_pnl_usd=long_leg_pnl,
        short_leg_pnl_usd=short_leg_pnl,
        long_funding_interval_hours=long_interval,
        short_funding_interval_hours=short_interval,
        long_next_funding_at=next_funding_at(long_interval, now),
        short_next_funding_at=next_funding_at(short_interval, now),
        funding_received_usd=_to_float(r["funding_received_usd"]) or 0.0,
        total_fees_usd=_to_float(r["fees_paid_usd"]) or 0.0,
        basis_pnl_usd=compute_unrealized_basis(
            long_leg_price=long_leg_price,
            short_leg_price=short_leg_price,
            long_quantity=long_qty,
            short_quantity=short_qty,
            long_current=long_curr,
            short_current=short_curr,
        ),
        basis_bps=_compute_basis_bps(long_ref, short_ref),
        long_maker_capture_pct=captures.get((r["id"], "open_long")),
        short_maker_capture_pct=captures.get((r["id"], "open_short")),
        long_book_depth_usd=None if long_book is None else long_book.depth_usd,
        short_book_depth_usd=None if short_book is None else short_book.depth_usd,
        long_book_spread_pct=None if long_book is None else long_book.bid_ask_pct,
        short_book_spread_pct=None if short_book is None else short_book.bid_ask_pct,
        long_book_checked_at=None if long_book is None else long_book.updated_at,
        short_book_checked_at=None if short_book is None else short_book.updated_at,
        long_mark_suspect=long_suspect,
        short_mark_suspect=short_suspect,
        long_mark_suspect_reason=long_reason,
        short_mark_suspect_reason=short_reason,
    )


def _leg_pnls(
    *,
    long_leg_price: float | None,
    short_leg_price: float | None,
    long_quantity: float | None,
    short_quantity: float | None,
    long_current: float | None,
    short_current: float | None,
) -> tuple[float | None, float | None]:
    """Per-leg M2M PnL against the daemon's latest mid quotes."""
    long_pnl = (
        basis_leg_pnl(entry=long_leg_price, current=long_current, qty=long_quantity, side="long")
        if long_leg_price is not None and long_quantity is not None and long_current is not None
        else None
    )
    short_pnl = (
        basis_leg_pnl(entry=short_leg_price, current=short_current, qty=short_quantity, side="short")
        if short_leg_price is not None and short_quantity is not None and short_current is not None
        else None
    )
    return long_pnl, short_pnl


def _to_float(value: Any) -> float | None:
    """Decimal columns are stored as TEXT; convert to float for JSON-friendly views."""
    if value is None or value == "":
        return None
    return float(str(value))


def _compute_basis_bps(long_ref: float | None, short_ref: float | None) -> float | None:
    """``(long_ref - short_ref) / mid * 10_000``; ``None`` when refs missing or mid is zero."""
    if long_ref is None or short_ref is None:
        return None
    mid = (long_ref + short_ref) / 2.0
    if mid == 0:  # pragma: no cover - mid==0 guard; both refs would have to be zero
        return None
    return (long_ref - short_ref) / mid * 10_000.0
