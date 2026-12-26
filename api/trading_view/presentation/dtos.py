"""Response DTOs for trading_view endpoints."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import Field

from api.api_platform.presentation.dtos import ApiResponseBase
from api.trading_view.domain.views import (
    EntryRejectionGroup,
    EntryRejections,
    FailedEntryFriction,
    FailedEntryGroup,
    MirrorComparisonRow,
    MirrorComparisonsAggregate,
    OpenPositionsAggregate,
    OpenPositionView,
    PnLAggregate,
    PnLDailyAggregate,
    PnLDailyItem,
    TradeView,
)


# Canonical close_reason enum mirrored from
# ``bot.domain.entities.position_types.ExitReason``. Only values that can be
# produced at close-time are listed (``entry_signal`` is opens-only and never
# appears in the trades feed).
CloseReason = Literal[
    "basis_diverged",
    "spread_reversed",
    "spread_decayed",
    "rate_stop_loss",
    "max_hold_exceeded",
    "take_profit",
    "manual",
    "liquidity_lost",
    "liquidated",
]


CLOSE_REASONS: frozenset[str] = frozenset(
    [
        "basis_diverged",
        "spread_reversed",
        "spread_decayed",
        "rate_stop_loss",
        "max_hold_exceeded",
        "take_profit",
        "manual",
        "liquidity_lost",
        "liquidated",
    ]
)


class OpenPositionItem(ApiResponseBase):
    id: str
    symbol: str
    state: str
    long_exchange: str
    short_exchange: str
    dex_side: str | None = Field(
        default=None,
        description=(
            "Which leg is on the DEX: 'long', 'short', or null when neither "
            "leg matches the bot's configured DEX venue list."
        ),
    )
    opened_at: datetime | None
    long_leg_quantity: float | None
    long_leg_price: float | None
    short_leg_quantity: float | None
    short_leg_price: float | None
    long_leg_notional_usd: float | None = Field(
        default=None,
        description="Size of the long leg at its entry price. null until the leg is filled.",
    )
    short_leg_notional_usd: float | None = Field(
        default=None,
        description="See long_leg_notional_usd.",
    )
    long_reference_price: float | None = Field(
        default=None,
        description=(
            "Mid quote at OPEN time, used only for basis_bps. Frozen - do not use as current mark. For live marks see long_current_price."
        ),
    )
    short_reference_price: float | None = Field(
        default=None,
        description=(
            "Mid quote at OPEN time, used only for basis_bps. Frozen - do not use as current mark. For live marks see short_current_price."
        ),
    )
    long_current_price: float | None = Field(
        default=None,
        description=(
            "Latest daemon-published mid for the long leg's venue. Same "
            "input that produces basis_pnl_usd; null when the daemon "
            "snapshot is missing."
        ),
    )
    short_current_price: float | None = Field(
        default=None,
        description=(
            "Latest daemon-published mid for the short leg's venue. Same "
            "input that produces basis_pnl_usd; null when the daemon "
            "snapshot is missing."
        ),
    )
    long_price_updated_at: datetime | None = Field(
        default=None,
        description=(
            "Daemon publish-time of long_current_price (UTC). Compare to now to flag a stale leg - an illiquid venue's last-traded price can freeze for hours while the other leg keeps ticking. Null when no price row was found."
        ),
    )
    short_price_updated_at: datetime | None = Field(
        default=None,
        description=("Daemon publish-time of short_current_price (UTC). See long_price_updated_at."),
    )
    long_leg_pnl_usd: float | None = Field(
        default=None,
        description=(
            "Mark-to-market PnL of the long leg: "
            "(long_current_price - long_leg_price) * |long_leg_quantity|. "
            "Sums with short_leg_pnl_usd to basis_pnl_usd."
        ),
    )
    short_leg_pnl_usd: float | None = Field(
        default=None,
        description=(
            "Mark-to-market PnL of the short leg: "
            "(short_leg_price - short_current_price) * |short_leg_quantity|. "
            "Sums with long_leg_pnl_usd to basis_pnl_usd."
        ),
    )
    long_funding_interval_hours: int | None = Field(
        default=None,
        description=(
            "Funding interval (hours) on the long leg's venue from the "
            "daemon's most recent funding_rates row. Typical values 1/4/8. "
            "Null when the daemon hasn't seen this (symbol,exchange) pair."
        ),
    )
    short_funding_interval_hours: int | None = Field(
        default=None,
        description=(
            "Funding interval (hours) on the short leg's venue from the "
            "daemon's most recent funding_rates row. Typical values 1/4/8. "
            "Null when the daemon hasn't seen this (symbol,exchange) pair."
        ),
    )
    long_next_funding_at: datetime | None = Field(
        default=None,
        description=(
            "Next UTC funding boundary on the long leg, strictly after "
            "request time. Computed from the interval; exchanges settle on "
            "midnight-aligned clock boundaries. Null when interval missing."
        ),
    )
    short_next_funding_at: datetime | None = Field(
        default=None,
        description=(
            "Next UTC funding boundary on the short leg, strictly after "
            "request time. Computed from the interval; exchanges settle on "
            "midnight-aligned clock boundaries. Null when interval missing."
        ),
    )
    funding_received_usd: float
    total_fees_usd: float = Field(
        description=(
            "Cumulative entry+exit fees attributed to this position so far. "
            "Together with funding_received_usd and basis_pnl_usd closes the "
            "identity unrealized = basis + funding - fees."
        )
    )
    basis_pnl_usd: float | None = Field(
        default=None,
        description=(
            "Mark-to-market basis PnL computed against the daemon's latest "
            "hourly mid prices. Null when current prices are missing for "
            "either leg."
        ),
    )
    unrealized_pnl_usd: float | None = Field(
        default=None,
        description="basis_pnl_usd + funding_received_usd - total_fees_usd. Null when basis_pnl_usd is.",
    )
    basis_bps: float | None = Field(
        default=None,
        description="(long_ref - short_ref) / mid * 10_000. Null when refs missing.",
    )
    long_maker_capture_pct: float | None = Field(
        default=None,
        description=(
            "Maker capture ratio (0.0-1.0) on the long leg's OPEN order fills. Null when no fills are recorded yet; 0.0 = all fills were taker; 1.0 = all fills were maker."
        ),
    )
    short_maker_capture_pct: float | None = Field(
        default=None,
        description=(
            "Maker capture ratio (0.0-1.0) on the short leg's OPEN order "
            "fills. Same semantics as long_maker_capture_pct."
        ),
    )
    long_book_depth_usd: float | None = Field(
        default=None,
        description=(
            "USD depth in the measurement band from the daemon's latest "
            "liquidity row for the long leg's venue. 0.0 with a non-null "
            "long_mark_suspect means the book was READ and is empty; null "
            "means no liquidity row was found."
        ),
    )
    short_book_depth_usd: float | None = Field(
        default=None,
        description="See long_book_depth_usd.",
    )
    long_book_spread_pct: float | None = Field(
        default=None,
        description=("Top-of-book bid/ask spread in percent (0.3 = 0.3%) from the same liquidity row."),
    )
    short_book_spread_pct: float | None = Field(
        default=None,
        description="See long_book_spread_pct.",
    )
    long_book_checked_at: datetime | None = Field(
        default=None,
        description=(
            "Collection time of the liquidity row behind the long leg's "
            "book fields (hourly cadence). Age it before trusting the flag."
        ),
    )
    short_book_checked_at: datetime | None = Field(
        default=None,
        description="See long_book_checked_at.",
    )
    long_mark_suspect: bool | None = Field(
        default=None,
        description=(
            "True = the long leg's book is broken for mark purposes (see long_mark_suspect_reason) - grey out this leg's mark-derived PnL instead of rendering phantom numbers. False = book measured and sane. null = the book was never measured - UNKNOWN, render as absence, never as a healthy leg. Display-only signal: no trading path reads it."
        ),
    )
    short_mark_suspect: bool | None = Field(
        default=None,
        description="See long_mark_suspect.",
    )
    long_mark_suspect_reason: str | None = Field(
        default=None,
        description=(
            "Why the long leg's mark is suspect: 'empty_book' (read and empty in the band - the mark echoes nothing) or 'wide_spread' (spread >= 2%, the mid is fiction). null when not suspect."
        ),
    )
    short_mark_suspect_reason: str | None = Field(
        default=None,
        description="See long_mark_suspect_reason.",
    )

    @classmethod
    def from_view(cls, v: OpenPositionView) -> OpenPositionItem:
        return cls(
            id=v.id,
            symbol=v.symbol,
            state=v.state,
            long_exchange=v.long_exchange,
            short_exchange=v.short_exchange,
            dex_side=v.dex_side,
            opened_at=v.opened_at,
            long_leg_quantity=v.long_leg_quantity,
            long_leg_price=v.long_leg_price,
            short_leg_quantity=v.short_leg_quantity,
            short_leg_price=v.short_leg_price,
            long_leg_notional_usd=v.long_leg_notional_usd,
            short_leg_notional_usd=v.short_leg_notional_usd,
            long_reference_price=v.long_reference_price,
            short_reference_price=v.short_reference_price,
            long_current_price=v.long_current_price,
            short_current_price=v.short_current_price,
            long_price_updated_at=v.long_price_updated_at,
            short_price_updated_at=v.short_price_updated_at,
            long_leg_pnl_usd=v.long_leg_pnl_usd,
            short_leg_pnl_usd=v.short_leg_pnl_usd,
            long_funding_interval_hours=v.long_funding_interval_hours,
            short_funding_interval_hours=v.short_funding_interval_hours,
            long_next_funding_at=v.long_next_funding_at,
            short_next_funding_at=v.short_next_funding_at,
            funding_received_usd=v.funding_received_usd,
            total_fees_usd=v.total_fees_usd,
            basis_pnl_usd=v.basis_pnl_usd,
            unrealized_pnl_usd=v.unrealized_pnl_usd,
            basis_bps=v.basis_bps,
            long_maker_capture_pct=v.long_maker_capture_pct,
            short_maker_capture_pct=v.short_maker_capture_pct,
            long_book_depth_usd=v.long_book_depth_usd,
            short_book_depth_usd=v.short_book_depth_usd,
            long_book_spread_pct=v.long_book_spread_pct,
            short_book_spread_pct=v.short_book_spread_pct,
            long_book_checked_at=v.long_book_checked_at,
            short_book_checked_at=v.short_book_checked_at,
            long_mark_suspect=v.long_mark_suspect,
            short_mark_suspect=v.short_mark_suspect,
            long_mark_suspect_reason=v.long_mark_suspect_reason,
            short_mark_suspect_reason=v.short_mark_suspect_reason,
        )


class OpenPositionsResponse(ApiResponseBase):
    items: list[OpenPositionItem]
    total: int
    equity_usd: float | None = Field(
        default=None,
        description=(
            "Capital base at request time: initial_capital (config) + sum of "
            "realized_pnl_usd of all closed trades. Null when initial_capital "
            "is missing from the bot's config."
        ),
    )
    open_price_pnl_usd: float = Field(
        default=0.0,
        description="Sum of basis_pnl_usd over the positions that have one. Booked when they close, not before.",
    )
    unpriced: int = Field(
        default=0,
        description="Positions left out of open_price_pnl_usd because a leg has no current price.",
    )

    @classmethod
    def from_aggregate(cls, agg: OpenPositionsAggregate) -> OpenPositionsResponse:
        return cls(
            items=[OpenPositionItem.from_view(v) for v in agg.items],
            total=len(agg.items),
            open_price_pnl_usd=agg.open_price_pnl_usd,
            unpriced=agg.unpriced,
            equity_usd=agg.equity_usd,
        )


class TradeItem(ApiResponseBase):
    """PnL identity:
    realized_pnl_usd = basis_pnl_usd + funding_received_usd - total_fees_usd
    """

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
    funding_received_usd: float = Field(description="Cumulative signed funding over the position's lifetime.")
    realized_pnl_usd: float = Field(description="Net PnL = basis + funding - fees. Operator-facing.")
    total_fees_usd: float = Field(description="Entry + exit fees, always >= 0.")
    basis_pnl_usd: float = Field(
        description=(
            "Pure price-spread PnL on both legs (no funding, no fees). "
            "Derived: realized_pnl_usd - funding_received_usd + total_fees_usd."
        ),
    )
    close_reason: str
    dex_side: str | None = Field(
        default=None,
        description=(
            "Which leg was on the DEX at close time: 'long' / 'short' / null. "
            "Resolved from the bot's current trading_dex config; for historical "
            "trades this is the *current* config, not a snapshot at close time."
        ),
    )

    @classmethod
    def from_view(cls, v: TradeView) -> TradeItem:
        return cls(
            id=v.id,
            position_id=v.position_id,
            symbol=v.symbol,
            long_exchange=v.long_exchange,
            short_exchange=v.short_exchange,
            opened_at=v.opened_at,
            closed_at=v.closed_at,
            duration_hours=v.duration_hours,
            long_entry_price=v.long_entry_price,
            long_exit_price=v.long_exit_price,
            short_entry_price=v.short_entry_price,
            short_exit_price=v.short_exit_price,
            quantity=v.quantity,
            funding_received_usd=v.funding_received_usd,
            realized_pnl_usd=v.realized_pnl_usd,
            total_fees_usd=v.total_fees_usd,
            basis_pnl_usd=v.basis_pnl_usd,
            close_reason=v.close_reason,
            dex_side=v.dex_side,
        )


class TradesResponse(ApiResponseBase):
    items: list[TradeItem]
    total: int
    limit: int
    offset: int
    equity_usd: float | None = Field(
        default=None,
        description=(
            "Capital base at request time (same definition as on /pnl/summary). "
            "Lets the UI render per-row '% of equity' in a single round-trip."
        ),
    )


class CloseReasonsResponse(ApiResponseBase):
    """Canonical enum for ``close_reason`` - feeds the dashboard's filter dropdown."""

    reasons: list[str]


class PnLSummaryResponse(ApiResponseBase):
    period: str = Field(
        description="Named window as requested (today/7d/30d/90d/all), or `custom` when since/until were passed."
    )
    since: datetime
    until: datetime = Field(
        description="Upper bound of the window: request time for named periods, the EXCLUSIVE `until` for custom."
    )
    trade_count: int
    realized_pnl_usd: float
    funding_pnl_usd: float
    fees_usd: float
    basis_pnl_usd: float = Field(description="Sum of basis_pnl_usd over the bucket. See TradeItem.basis_pnl_usd.")
    equity_usd: float | None = Field(
        default=None,
        description=(
            "Capital base at `until`: initial_capital + cumulative realized_pnl "
            "of trades closed at-or-before `until`. Null when initial_capital "
            "is unavailable in the bot's config."
        ),
    )
    realized_pnl_pct: float | None = Field(default=None, description="realized_pnl_usd / equity_usd * 100.")
    funding_pnl_pct: float | None = Field(default=None, description="funding_pnl_usd / equity_usd * 100.")
    fees_pct: float | None = Field(default=None, description="fees_usd / equity_usd * 100.")
    basis_pnl_pct: float | None = Field(default=None, description="basis_pnl_usd / equity_usd * 100.")
    by_symbol: dict[str, float]
    by_long_exchange: dict[str, float]
    by_short_exchange: dict[str, float]

    @classmethod
    def from_aggregate(cls, a: PnLAggregate) -> PnLSummaryResponse:
        return cls(
            period=a.period,
            since=a.since,
            until=a.until,
            trade_count=a.trade_count,
            realized_pnl_usd=a.realized_pnl_usd,
            funding_pnl_usd=a.funding_pnl_usd,
            fees_usd=a.fees_usd,
            basis_pnl_usd=a.basis_pnl_usd,
            equity_usd=a.equity_usd,
            realized_pnl_pct=a.realized_pnl_pct,
            funding_pnl_pct=a.funding_pnl_pct,
            fees_pct=a.fees_pct,
            basis_pnl_pct=a.basis_pnl_pct,
            by_symbol=a.by_symbol,
            by_long_exchange=a.by_long_exchange,
            by_short_exchange=a.by_short_exchange,
        )


class PnLDailyItemDTO(ApiResponseBase):
    """One UTC-day bucket. Gap-filled days carry trade_count=0 and zero amounts."""

    date: date
    trade_count: int
    realized_pnl_usd: float
    funding_pnl_usd: float
    fees_usd: float
    basis_pnl_usd: float
    equity_usd: float | None = Field(
        default=None,
        description=(
            "Capital base at end-of-day for this bucket: initial_capital + sum "
            "of realized_pnl_usd of every trade closed up to that day's UTC "
            "end. Null when initial_capital is missing from the bot config."
        ),
    )

    @classmethod
    def from_item(cls, i: PnLDailyItem) -> PnLDailyItemDTO:
        return cls(
            date=i.date,
            trade_count=i.trade_count,
            realized_pnl_usd=i.realized_pnl_usd,
            funding_pnl_usd=i.funding_pnl_usd,
            fees_usd=i.fees_usd,
            basis_pnl_usd=i.basis_pnl_usd,
            equity_usd=i.equity_usd,
        )


class PnLDailyResponse(ApiResponseBase):
    period: str = Field(
        description="Named window as requested (today/7d/30d/90d/all), or `custom` when since/until were passed."
    )
    since: datetime
    until: datetime = Field(
        description="Upper bound of the window: request time for named periods, the EXCLUSIVE `until` for custom."
    )
    items: list[PnLDailyItemDTO]

    @classmethod
    def from_aggregate(cls, a: PnLDailyAggregate) -> PnLDailyResponse:
        return cls(
            period=a.period,
            since=a.since,
            until=a.until,
            items=[PnLDailyItemDTO.from_item(i) for i in a.items],
        )


class FailedEntryGroupDTO(ApiResponseBase):
    group_id: str = Field(
        description="Phantom position id the aborted open pre-allocated, or `order:<id>` for orders that never linked to a position."
    )
    symbol: str
    exchanges: list[str]
    orders: int
    fees_usd: float
    fees_unmeasured_usd: float = Field(
        description="Configured taker cost of this group's fills that recorded no fee. An estimate, kept out of fees_usd."
    )
    unmeasured_fee_fills: int
    unbounded_fee_fills: int
    price_pnl_usd: float | None = Field(
        description="Round-trip price PnL (cash-in positive). null when the group does not reconcile - an unwind order missing from the DB, quantities that do not match, or a fill without a price. null means UNMEASURED, never zero."
    )
    paired: bool
    last_activity_at: datetime

    @classmethod
    def from_group(cls, g: FailedEntryGroup) -> FailedEntryGroupDTO:
        return cls(
            group_id=g.group_id,
            symbol=g.symbol,
            exchanges=list(g.exchanges),
            orders=g.orders,
            fees_usd=g.fees_usd,
            fees_unmeasured_usd=g.fees_unmeasured_usd,
            unmeasured_fee_fills=g.unmeasured_fee_fills,
            unbounded_fee_fills=g.unbounded_fee_fills,
            price_pnl_usd=g.price_pnl_usd,
            paired=g.paired,
            last_activity_at=g.last_activity_at,
        )


class FailedEntryFrictionResponse(ApiResponseBase):
    """Cost of aborted opens - filled orders whose position row never survived."""

    period: str = Field(
        description="Named window as requested (today/7d/30d/90d/all), or `custom` when since/until were passed."
    )
    since: datetime
    until: datetime
    orders: int
    groups: int
    paired_groups: int = Field(
        description="Groups whose round-trip reconciles; disambiguates a zero paired_price_pnl_usd (0 paired groups = the number is vacuous, not a measured break-even)."
    )
    unpaired_groups: int
    fees_usd: float = Field(description="Fees actually RECORDED on the orphan orders.")
    fees_unmeasured_usd: float = Field(
        description="Configured taker cost of the fills that recorded no fee - an ESTIMATE, never added to fees_usd. Read unmeasured_fee_fills first: 0.0 with 0 fills means every fee was recorded; 0.0 with fills > 0 means the estimate could not be made."
    )
    unmeasured_fee_fills: int = Field(description="Orphan fills carrying no fee and no fees_source.")
    unbounded_fee_fills: int = Field(
        description="Of those, the ones the estimate cannot reach either: no configured taker rate for the venue, or no fill price/quantity."
    )
    paired_price_pnl_usd: float = Field(description="Price PnL summed over reconciled groups only.")
    net_usd: float = Field(
        description="paired_price_pnl_usd - fees_usd: the RECORDED floor of the friction. Unpaired price legs are excluded, not assumed zero."
    )
    net_bound_usd: float = Field(
        description="net_usd - fees_unmeasured_usd: the worst case the evidence supports. Still a floor while unpaired_groups or unbounded_fee_fills is non-zero."
    )
    items: list[FailedEntryGroupDTO] = Field(
        description="Per-group breakdown, newest first, capped at 200 rows; `groups` exceeding len(items) marks truncation."
    )

    @classmethod
    def from_aggregate(cls, a: FailedEntryFriction) -> FailedEntryFrictionResponse:
        return cls(
            period=a.period,
            since=a.since,
            until=a.until,
            orders=a.orders,
            groups=a.groups,
            paired_groups=a.paired_groups,
            unpaired_groups=a.unpaired_groups,
            fees_usd=a.fees_usd,
            fees_unmeasured_usd=a.fees_unmeasured_usd,
            unmeasured_fee_fills=a.unmeasured_fee_fills,
            unbounded_fee_fills=a.unbounded_fee_fills,
            paired_price_pnl_usd=a.paired_price_pnl_usd,
            net_usd=a.net_usd,
            net_bound_usd=a.net_bound_usd,
            items=[FailedEntryGroupDTO.from_group(g) for g in a.items],
        )


class EntryRejectionItem(ApiResponseBase):
    symbol: str
    long_exchange: str
    short_exchange: str
    reason: str = Field(description="The engine's RejectionReason, or 'unsafe_margin'.")
    venues: list[str] = Field(description="For 'unsafe_margin': the venues short of margin. Empty otherwise.")
    times: int = Field(
        description=(
            "Records in the journal. The engine writes every refused attempt, but a shortage of margin "
            "once an hour and an amount under the lot size once per start."
        ),
    )
    first_at: datetime
    last_at: datetime

    @classmethod
    def from_view(cls, v: EntryRejectionGroup) -> EntryRejectionItem:
        return cls(
            symbol=v.symbol,
            long_exchange=v.long_exchange,
            short_exchange=v.short_exchange,
            reason=v.reason,
            venues=list(v.venues),
            times=v.times,
            first_at=v.first_at,
            last_at=v.last_at,
        )


class EntryRejectionsResponse(ApiResponseBase):
    available: bool = Field(description="false: the engine's database is on a schema without the journal's view.")
    since: datetime
    records: int = Field(description="All records in the window, the sum of `times` over every group.")
    total: int = Field(description="Groups in the window. `items` holds the latest 200 of them.")
    items: list[EntryRejectionItem]

    @classmethod
    def from_view(cls, v: EntryRejections) -> EntryRejectionsResponse:
        return cls(
            available=v.available,
            since=v.since,
            records=sum(g.times for g in v.groups),
            total=len(v.groups),
            items=[EntryRejectionItem.from_view(g) for g in v.groups[:200]],
        )


def _opt_float(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


class MirrorComparisonItem(ApiResponseBase):
    live_position_id: str
    symbol: str
    long_exchange: str
    short_exchange: str
    late: bool = Field(description="Opened by reconcile, not the doorbell - fill deltas are null by design.")
    quality: str | None = Field(
        default=None,
        description="null = clean.",
    )
    unquotable_venue: str | None
    live_close_reason: str | None
    live_opened_at: datetime | None
    live_closed_at: datetime | None
    delta_confirm_sec: float | None
    delta_notify_sec: float | None = Field(description="Open doorbell latency; null for late mirrors.")
    delta_notify_close_sec: float | None = Field(description="Close doorbell latency (recorded since migration 0019).")
    delta_fill_open_long_usd: float | None
    delta_fill_open_short_usd: float | None
    delta_fill_close_long_usd: float | None
    delta_fill_close_short_usd: float | None
    delta_funding_usd: float | None = Field(
        description="sim accrual minus live's IN-WINDOW NET (window-fair since 0019: live funding copied at mirror open is subtracted). Positive = the model over-accrues."
    )
    delta_fees_usd: float | None
    live_realized_usd: float | None
    sim_realized_usd: float | None

    @classmethod
    def from_row(cls, r: MirrorComparisonRow) -> MirrorComparisonItem:
        f = _opt_float
        return cls(
            live_position_id=r.live_position_id,
            symbol=r.symbol,
            long_exchange=r.long_exchange,
            short_exchange=r.short_exchange,
            late=r.late,
            quality=r.quality,
            unquotable_venue=r.unquotable_venue,
            live_close_reason=r.live_close_reason,
            live_opened_at=r.live_opened_at,
            live_closed_at=r.live_closed_at,
            delta_confirm_sec=f(r.delta_confirm_sec),
            delta_notify_sec=f(r.delta_notify_sec),
            delta_notify_close_sec=f(r.delta_notify_close_sec),
            delta_fill_open_long_usd=f(r.delta_fill_open_long_usd),
            delta_fill_open_short_usd=f(r.delta_fill_open_short_usd),
            delta_fill_close_long_usd=f(r.delta_fill_close_long_usd),
            delta_fill_close_short_usd=f(r.delta_fill_close_short_usd),
            delta_funding_usd=f(r.delta_funding_usd),
            delta_fees_usd=f(r.delta_fees_usd),
            live_realized_usd=f(r.live_realized_usd),
            sim_realized_usd=f(r.sim_realized_usd),
        )


class MirrorComparisonsResponse(ApiResponseBase):
    """The shadow bot's reason to exist, on the wire."""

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
    realized_gap_usd: float = Field(description="Sum over measured rows: live_realized - sim_realized.")
    fills_usd: float = Field(
        description="sum  delta fill (open+close, both legs) - the price of reality on execution."
    )
    funding_usd: float = Field(description="sum  delta funding (window-fair).")
    fees_usd: float = Field(description="sum  delta fees (model minus actual).")
    residual_usd: float = Field(
        description="The named remainder the three axes do not explain. Growth here is a finding, not noise."
    )
    items: list[MirrorComparisonItem]

    @classmethod
    def from_aggregate(cls, a: MirrorComparisonsAggregate) -> MirrorComparisonsResponse:
        return cls(
            period=a.period,
            since=a.since,
            until=a.until,
            closed_total=a.closed_total,
            measured=a.measured,
            late_excluded=a.late_excluded,
            quality_excluded=a.quality_excluded,
            open_mirrors=a.open_mirrors,
            counterfactual_skipped=a.counterfactual_skipped,
            unquotable_total=a.unquotable_total,
            realized_gap_usd=float(a.realized_gap_usd),
            fills_usd=float(a.fills_usd),
            funding_usd=float(a.funding_usd),
            fees_usd=float(a.fees_usd),
            residual_usd=float(a.residual_usd),
            items=[MirrorComparisonItem.from_row(r) for r in a.items],
        )
