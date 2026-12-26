"""Read-DTOs for trading_view (domain layer - no infra deps)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class OpenPositionView:
    """A single open / pending / unknown position projected for the dashboard."""

    id: str
    symbol: str
    state: str
    long_exchange: str
    short_exchange: str
    dex_side: str | None
    opened_at: datetime | None
    long_leg_quantity: float | None
    long_leg_price: float | None
    short_leg_quantity: float | None
    short_leg_price: float | None
    long_reference_price: float | None
    short_reference_price: float | None
    long_current_price: float | None
    short_current_price: float | None
    # Daemon publish-time of each leg's current price. Lets the UI flag a stale
    # leg (e.g. illiquid venue whose last-traded price froze) instead of
    # silently showing a frozen PnL.
    long_price_updated_at: datetime | None
    short_price_updated_at: datetime | None
    long_leg_pnl_usd: float | None
    short_leg_pnl_usd: float | None
    long_funding_interval_hours: int | None
    short_funding_interval_hours: int | None
    long_next_funding_at: datetime | None
    short_next_funding_at: datetime | None
    funding_received_usd: float
    total_fees_usd: float
    basis_pnl_usd: float | None
    basis_bps: float | None
    long_maker_capture_pct: float | None
    short_maker_capture_pct: float | None
    # Per-leg book facts from the daemon's latest liquidity snapshot, so the UI
    # can grey a leg whose mark price is fiction (emptied or blown-out book)
    # instead of showing phantom PnL. ``*_mark_suspect`` speaks two-zeros: None
    # = the book was never measured (unknown), False = measured and sane, True
    # = measured and broken (``*_mark_suspect_reason``: "empty_book" |
    # "wide_spread").
    long_book_depth_usd: float | None = None
    short_book_depth_usd: float | None = None
    long_book_spread_pct: float | None = None
    short_book_spread_pct: float | None = None
    long_book_checked_at: datetime | None = None
    short_book_checked_at: datetime | None = None
    long_mark_suspect: bool | None = None
    short_mark_suspect: bool | None = None
    long_mark_suspect_reason: str | None = None
    short_mark_suspect_reason: str | None = None

    @property
    def unrealized_pnl_usd(self) -> float | None:
        if self.basis_pnl_usd is None:
            return None
        return self.basis_pnl_usd + self.funding_received_usd - self.total_fees_usd

    @property
    def long_leg_notional_usd(self) -> float | None:
        return _notional(self.long_leg_quantity, self.long_leg_price)

    @property
    def short_leg_notional_usd(self) -> float | None:
        return _notional(self.short_leg_quantity, self.short_leg_price)


def _notional(quantity: float | None, price: float | None) -> float | None:
    return None if quantity is None or price is None else abs(quantity) * price


@dataclass(frozen=True, slots=True)
class EntryRejectionGroup:
    """One pair of venues the engine refused for one reason, however often it did."""

    symbol: str
    long_exchange: str
    short_exchange: str
    reason: str
    venues: tuple[str, ...]
    times: int
    first_at: datetime
    last_at: datetime


@dataclass(frozen=True, slots=True)
class EntryRejections:
    available: bool
    since: datetime
    groups: list[EntryRejectionGroup]


@dataclass(frozen=True, slots=True)
class TradeView:
    id: int
    position_id: str
    symbol: str
    long_exchange: str
    short_exchange: str
    opened_at: datetime
    closed_at: datetime
    duration_hours: float
    long_entry_price: float
    long_exit_price: float
    short_entry_price: float
    short_exit_price: float
    quantity: float
    funding_received_usd: float
    realized_pnl_usd: float
    total_fees_usd: float
    basis_pnl_usd: float
    close_reason: str
    dex_side: str | None


@dataclass(frozen=True, slots=True)
class PnLAggregate:
    """Period-bound PnL summary computed in-app from TradeView list."""

    period: str  # "today" | "7d" | "30d" | "90d" | "all"
    since: datetime
    until: datetime
    trade_count: int
    realized_pnl_usd: float
    funding_pnl_usd: float
    fees_usd: float
    basis_pnl_usd: float
    equity_usd: float | None
    realized_pnl_pct: float | None
    funding_pnl_pct: float | None
    fees_pct: float | None
    basis_pnl_pct: float | None
    by_symbol: dict[str, float]
    by_long_exchange: dict[str, float]
    by_short_exchange: dict[str, float]


@dataclass(frozen=True, slots=True)
class PnLDailyItem:
    """One bucket of daily PnL - gap-filled rows are zeroed but kept."""

    date: date
    trade_count: int
    realized_pnl_usd: float
    funding_pnl_usd: float
    fees_usd: float
    basis_pnl_usd: float
    equity_usd: float | None


@dataclass(frozen=True, slots=True)
class PnLDailyAggregate:
    period: str
    since: datetime
    until: datetime
    items: list[PnLDailyItem]


@dataclass(frozen=True, slots=True)
class OpenPositionsAggregate:
    """Wrapped list with anchor equity so the UI can render per-row %-of-equity."""

    items: list[OpenPositionView]
    equity_usd: float | None

    @property
    def open_price_pnl_usd(self) -> float:
        """Price move of the positions that have a current price on both legs."""
        return sum(p.basis_pnl_usd for p in self.items if p.basis_pnl_usd is not None)

    @property
    def unpriced(self) -> int:
        return sum(p.basis_pnl_usd is None for p in self.items)


@dataclass(frozen=True, slots=True)
class OrphanOrderRow:
    """One filled order with no surviving position row."""

    order_id: str
    position_id: str | None
    leg_role: str
    exchange: str
    symbol: str
    fill_price: float | None
    filled_quantity: float | None
    fees_paid_usd: float
    fees_source: str | None
    happened_at: datetime


@dataclass(frozen=True, slots=True)
class FailedEntryGroup:
    """Orders that belong to one aborted open (grouped by phantom id)."""

    group_id: str
    symbol: str
    exchanges: tuple[str, ...]
    orders: int
    fees_usd: float
    fees_unmeasured_usd: float
    unmeasured_fee_fills: int
    unbounded_fee_fills: int
    price_pnl_usd: float | None
    paired: bool
    last_activity_at: datetime


@dataclass(frozen=True, slots=True)
class FailedEntryFriction:
    """Aggregate cost of aborted opens over a period."""

    period: str
    since: datetime
    until: datetime
    orders: int
    groups: int
    paired_groups: int
    unpaired_groups: int
    fees_usd: float
    fees_unmeasured_usd: float
    unmeasured_fee_fills: int
    unbounded_fee_fills: int
    paired_price_pnl_usd: float
    net_usd: float
    net_bound_usd: float
    items: list[FailedEntryGroup]


@dataclass(frozen=True, slots=True)
class MirrorComparisonRow:
    """One closed shadow comparison, raw from the view."""

    live_position_id: str
    symbol: str
    long_exchange: str
    short_exchange: str
    late: bool
    quality: str | None
    unquotable_venue: str | None
    live_close_reason: str | None
    live_opened_at: datetime | None
    live_closed_at: datetime | None
    delta_confirm_sec: Decimal | None
    delta_notify_sec: Decimal | None
    delta_notify_close_sec: Decimal | None
    delta_fill_open_long_usd: Decimal | None
    delta_fill_open_short_usd: Decimal | None
    delta_fill_close_long_usd: Decimal | None
    delta_fill_close_short_usd: Decimal | None
    delta_funding_usd: Decimal | None
    delta_fees_usd: Decimal | None
    live_realized_usd: Decimal | None
    sim_realized_usd: Decimal | None


@dataclass(frozen=True, slots=True)
class MirrorComparisonsAggregate:
    """Period aggregate with the decomposition over MEASURABLE rows only."""

    period: str
    since: datetime
    until: datetime
    closed_total: int
    measured: int
    late_excluded: int
    quality_excluded: int
    open_mirrors: int
    counterfactual_skipped: int
    unquotable_total: int
    realized_gap_usd: Decimal
    fills_usd: Decimal
    funding_usd: Decimal
    fees_usd: Decimal
    residual_usd: Decimal
    items: list[MirrorComparisonRow]
