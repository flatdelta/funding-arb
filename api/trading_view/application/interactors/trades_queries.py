"""Trade-side query interactors - list + PnL aggregations."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from api.trading_view.application.equity import compute_equity, safe_pct
from api.trading_view.application.ports import InitialCapitalPort, TradesPort
from api.trading_view.domain.views import (
    PnLAggregate,
    PnLDailyAggregate,
    PnLDailyItem,
    TradeView,
)


# Hard cap so a misconfigured client can't pull the entire journal in one shot.
_MAX_LIMIT = 1000


@dataclass(frozen=True, slots=True)
class TradesPage:
    """Paginated trades plus the anchor equity at request time."""

    items: list[TradeView]
    total: int
    limit: int
    offset: int
    equity_usd: float | None


class ListTradesInteractor:
    def __init__(
        self,
        reader: TradesPort,
        initial_capital: InitialCapitalPort,
    ) -> None:
        self._reader = reader
        self._initial_capital = initial_capital

    async def execute(
        self,
        mode: str,
        *,
        since: datetime,
        until: datetime | None = None,
        symbol: str | None = None,
        long_exchange: str | None = None,
        short_exchange: str | None = None,
        close_reason: str | None = None,
        limit: int = 100,
        offset: int = 0,
        now: datetime | None = None,
    ) -> TradesPage:
        capped = min(max(limit, 1), _MAX_LIMIT)
        items = await self._reader.list_since(
            mode,
            since,
            until=until,
            symbol=symbol,
            long_exchange=long_exchange,
            short_exchange=short_exchange,
            close_reason=close_reason,
            limit=capped,
            offset=offset,
        )
        total = await self._reader.count_since(
            mode,
            since,
            until=until,
            symbol=symbol,
            long_exchange=long_exchange,
            short_exchange=short_exchange,
            close_reason=close_reason,
        )
        cap = self._initial_capital.for_mode(mode)
        if cap is None:
            equity: float | None = None
        else:
            anchor = now if now is not None else datetime.now(UTC)
            realized = await self._reader.realized_pnl_until(mode, anchor)
            equity = compute_equity(initial_capital=cap, realized_pnl_until=realized)
        return TradesPage(items=items, total=total, limit=capped, offset=offset, equity_usd=equity)


# PnL aggregations


_PERIOD_DELTAS: dict[str, timedelta | None] = {
    "today": timedelta(days=1),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
    "all": None,
}

# Echoed as the response ``period`` when the caller supplied explicit bounds.
CUSTOM_PERIOD = "custom"


def _resolve_window(period: str, anchor: datetime) -> datetime:
    if period not in _PERIOD_DELTAS:
        raise ValueError(f"unsupported period: {period}")
    delta = _PERIOD_DELTAS[period]
    return datetime.fromtimestamp(0, tz=UTC) if delta is None else anchor - delta


def _resolve_bounds(
    *,
    period: str,
    since: datetime | None,
    until: datetime | None,
    anchor: datetime,
) -> tuple[str, datetime, datetime]:
    """Resolve (label, since, until) for a PnL aggregation."""
    if since is not None or until is not None:
        if since is None or until is None:
            raise ValueError("custom range needs both since and until")
        if since >= until:
            raise ValueError("since must be strictly before until")
        return CUSTOM_PERIOD, since, until
    return period, _resolve_window(period, anchor), anchor


class GetPnLSummaryInteractor:
    """Fold trades into per-period and per-dimension aggregates."""

    def __init__(
        self,
        reader: TradesPort,
        initial_capital: InitialCapitalPort,
    ) -> None:
        self._reader = reader
        self._initial_capital = initial_capital

    async def execute(
        self,
        mode: str,
        period: str = "30d",
        now: datetime | None = None,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> PnLAggregate:
        anchor = now if now is not None else datetime.now(UTC)
        label, lo, hi = _resolve_bounds(period=period, since=since, until=until, anchor=anchor)

        # Page through with a generous cap; 5000 trades comfortably fit in
        # memory. Named periods keep the upper bound open (no trade closes in
        # the future), custom windows cap the query at their exclusive `hi`.
        items = await self._reader.list_since(
            mode, lo, until=(hi if label == CUSTOM_PERIOD else None), limit=_MAX_LIMIT, offset=0
        )

        cap = self._initial_capital.for_mode(mode)
        if cap is None:
            equity: float | None = None
        else:
            # Equity anchors at the window's end: "now" for named periods
            # (unchanged), the exclusive `hi` for custom windows - shifted 1us
            # back because realized_pnl_until is inclusive.
            equity_anchor = anchor if label != CUSTOM_PERIOD else hi - timedelta(microseconds=1)
            realized_until = await self._reader.realized_pnl_until(mode, equity_anchor)
            equity = compute_equity(initial_capital=cap, realized_pnl_until=realized_until)

        return _fold_pnl(items, period=label, since=lo, until=hi, equity_usd=equity)


class GetPnLDailyInteractor:
    """Bucket trades by closed-at date (UTC) and gap-fill the period."""

    def __init__(
        self,
        reader: TradesPort,
        initial_capital: InitialCapitalPort,
    ) -> None:
        self._reader = reader
        self._initial_capital = initial_capital

    async def execute(
        self,
        mode: str,
        period: str = "30d",
        now: datetime | None = None,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> PnLDailyAggregate:
        anchor = now if now is not None else datetime.now(UTC)
        label, lo, hi = _resolve_bounds(period=period, since=since, until=until, anchor=anchor)
        items = await self._reader.list_since(
            mode, lo, until=(hi if label == CUSTOM_PERIOD else None), limit=_MAX_LIMIT, offset=0
        )

        # Fold by UTC date.
        by_day: dict[date, _DailyAccumulator] = defaultdict(_DailyAccumulator)
        for t in items:
            day = t.closed_at.astimezone(UTC).date()
            acc = by_day[day]
            acc.trade_count += 1
            acc.realized += t.realized_pnl_usd
            acc.funding += t.funding_received_usd
            acc.fees += t.total_fees_usd
            acc.basis += t.basis_pnl_usd

        # Equity baseline = initial_capital + realized PnL of every trade that
        # closed strictly before the first emitted day. We then walk forward,
        # adding each day's realized to keep a running per-day denominator.
        cap = self._initial_capital.for_mode(mode)
        # Gap-fill: emit a zero-row for every UTC day of the window. ``all``
        # would create thousands of rows from epoch - instead use the first
        # observed day as the lower bound.
        if label == "all":
            if not by_day:
                return PnLDailyAggregate(period=label, since=lo, until=hi, items=[])
            start_date = min(by_day.keys())
        else:
            start_date = lo.astimezone(UTC).date()
        if label == CUSTOM_PERIOD:
            end_date = (hi - timedelta(microseconds=1)).astimezone(UTC).date()
        else:
            end_date = hi.astimezone(UTC).date()

        if cap is None:
            running_equity: float | None = None
        else:
            # Anchor before the first item we'll fold. ``lo`` is the window's
            # lower bound, not start-of-day, so this matches the cutoff used by
            # ``list_since`` exactly - no trades are double-counted or missed
            # across the boundary.
            realized_before = await self._reader.realized_pnl_until(mode, lo - timedelta(microseconds=1))
            running_equity = cap + realized_before

        out: list[PnLDailyItem] = []
        cursor = start_date
        while cursor <= end_date:
            acc = by_day.get(cursor, _DailyAccumulator())
            if running_equity is not None:
                running_equity = running_equity + acc.realized
                day_equity: float | None = running_equity
            else:
                day_equity = None
            out.append(
                PnLDailyItem(
                    date=cursor,
                    trade_count=acc.trade_count,
                    realized_pnl_usd=acc.realized,
                    funding_pnl_usd=acc.funding,
                    fees_usd=acc.fees,
                    basis_pnl_usd=acc.basis,
                    equity_usd=day_equity,
                )
            )
            cursor = cursor + timedelta(days=1)

        return PnLDailyAggregate(period=label, since=lo, until=hi, items=out)


@dataclass
class _DailyAccumulator:
    trade_count: int = 0
    realized: float = 0.0
    funding: float = 0.0
    fees: float = 0.0
    basis: float = 0.0


def _fold_pnl(
    items: Iterable[TradeView],
    *,
    period: str,
    since: datetime,
    until: datetime,
    equity_usd: float | None,
) -> PnLAggregate:
    realized = 0.0
    funding = 0.0
    fees = 0.0
    basis = 0.0
    by_symbol: dict[str, float] = defaultdict(float)
    by_long: dict[str, float] = defaultdict(float)
    by_short: dict[str, float] = defaultdict(float)
    count = 0

    for t in items:
        count += 1
        realized += t.realized_pnl_usd
        funding += t.funding_received_usd
        fees += t.total_fees_usd
        basis += t.basis_pnl_usd
        by_symbol[t.symbol] += t.realized_pnl_usd
        by_long[t.long_exchange] += t.realized_pnl_usd
        by_short[t.short_exchange] += t.realized_pnl_usd

    return PnLAggregate(
        period=period,
        since=since,
        until=until,
        trade_count=count,
        realized_pnl_usd=realized,
        funding_pnl_usd=funding,
        fees_usd=fees,
        basis_pnl_usd=basis,
        equity_usd=equity_usd,
        realized_pnl_pct=safe_pct(realized, equity_usd),
        funding_pnl_pct=safe_pct(funding, equity_usd),
        fees_pct=safe_pct(fees, equity_usd),
        basis_pnl_pct=safe_pct(basis, equity_usd),
        by_symbol=dict(by_symbol),
        by_long_exchange=dict(by_long),
        by_short_exchange=dict(by_short),
    )
