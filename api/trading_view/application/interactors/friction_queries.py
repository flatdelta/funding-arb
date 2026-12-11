"""The reader returns raw orphan orders; every piece of judgement - grouping, round-trip pairing, sign
math, the measured/unmeasured distinction - lives here where it is unit-testable without a database.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from api.trading_view.application.interactors.trades_queries import _resolve_bounds
from api.trading_view.application.ports import OrphanOrdersPort, TakerFeesPort
from api.trading_view.domain.views import FailedEntryFriction, FailedEntryGroup, OrphanOrderRow


# Filled-but-not-finalized opens legitimately have no position row for a few
# seconds; anything younger than this is in-flight, not friction.
_SETTLE_GRACE = timedelta(minutes=15)

# Quantity reconciliation tolerance (see module docstring).
_QTY_ABS_TOL = 1e-9
_QTY_REL_TOL = 1e-4

# Response cap - the totals always cover everything; only the per-group
# breakdown is truncated (newest first). ``groups`` > ``len(items)`` is the
# visible truncation marker.
_MAX_GROUPS = 200

# Cash sign per leg role: +1 = sell (cash in), -1 = buy (cash out).
_ROLE_SIGN = {
    "open_long": -1.0,
    "open_short": 1.0,
    "rollback_long": 1.0,
    "rollback_short": -1.0,
    "close_long": 1.0,
    "close_short": -1.0,
}
_OPEN_ROLES = frozenset({"open_long", "open_short"})

_UNRECORDED_FEE_SOURCES = frozenset({"unknown", ""})


def _fee_is_unrecorded(row: OrphanOrderRow) -> bool:
    """Did this fill record a fee at all?"""
    if row.fees_paid_usd != 0.0:
        return False
    source = (row.fees_source or "").strip().lower()
    return source in _UNRECORDED_FEE_SOURCES


def _fee_estimate(row: OrphanOrderRow, taker_rates: Mapping[str, float]) -> float | None:
    rate = taker_rates.get(row.exchange.strip().lower())
    if rate is None or row.fill_price is None or row.filled_quantity is None:
        return None
    return abs(row.fill_price * row.filled_quantity) * rate


@dataclass(frozen=True, slots=True)
class _SubLeg:
    """Accumulator for one (exchange, symbol) sub-leg inside a group."""

    opened_qty: float
    unwound_qty: float
    cash: float
    tainted: bool  # a fill without price/quantity, or an unknown role


def _fold_subleg(acc: _SubLeg, row: OrphanOrderRow) -> _SubLeg:
    sign = _ROLE_SIGN.get(row.leg_role)
    if sign is None or row.fill_price is None or row.filled_quantity is None:
        return _SubLeg(acc.opened_qty, acc.unwound_qty, acc.cash, tainted=True)
    qty = abs(row.filled_quantity)
    opened = acc.opened_qty + (qty if row.leg_role in _OPEN_ROLES else 0.0)
    unwound = acc.unwound_qty + (qty if row.leg_role not in _OPEN_ROLES else 0.0)
    return _SubLeg(opened, unwound, acc.cash + sign * row.fill_price * qty, acc.tainted)


def _subleg_reconciles(leg: _SubLeg) -> bool:
    if leg.tainted or leg.opened_qty <= 0.0 or leg.unwound_qty <= 0.0:
        return False
    return abs(leg.opened_qty - leg.unwound_qty) <= max(_QTY_ABS_TOL, _QTY_REL_TOL * leg.opened_qty)


def _fold_group(
    group_id: str,
    rows: list[OrphanOrderRow],
    taker_rates: Mapping[str, float],
) -> FailedEntryGroup:
    sublegs: dict[tuple[str, str], _SubLeg] = defaultdict(lambda: _SubLeg(0.0, 0.0, 0.0, tainted=False))
    for row in rows:
        key = (row.exchange, row.symbol)
        sublegs[key] = _fold_subleg(sublegs[key], row)
    paired = all(_subleg_reconciles(leg) for leg in sublegs.values())

    unrecorded = [r for r in rows if _fee_is_unrecorded(r)]
    estimates = [_fee_estimate(r, taker_rates) for r in unrecorded]
    return FailedEntryGroup(
        group_id=group_id,
        symbol=rows[0].symbol,
        exchanges=tuple(sorted({r.exchange for r in rows})),
        orders=len(rows),
        fees_usd=sum(r.fees_paid_usd for r in rows),
        fees_unmeasured_usd=sum(e for e in estimates if e is not None),
        unmeasured_fee_fills=len(unrecorded),
        unbounded_fee_fills=sum(1 for e in estimates if e is None),
        price_pnl_usd=sum(leg.cash for leg in sublegs.values()) if paired else None,
        paired=paired,
        last_activity_at=max(r.happened_at for r in rows),
    )


class GetFailedEntryFrictionInteractor:
    def __init__(self, reader: OrphanOrdersPort, taker_fees: TakerFeesPort) -> None:
        self._reader = reader
        self._taker_fees = taker_fees

    async def execute(
        self,
        mode: str,
        *,
        period: str = "30d",
        since: datetime | None = None,
        until: datetime | None = None,
        now: datetime | None = None,
    ) -> FailedEntryFriction:
        anchor = now if now is not None else datetime.now(UTC)
        label, lo, hi = _resolve_bounds(period=period, since=since, until=until, anchor=anchor)
        rows = await self._reader.list_orphans(
            mode,
            since=lo,
            until=hi,
            settled_before=anchor - _SETTLE_GRACE,
        )

        by_group: dict[str, list[OrphanOrderRow]] = defaultdict(list)
        for row in rows:
            # NULL position_id = an abandoned open that never linked; each such
            # order is its own group - there is nothing to pair it against.
            by_group[row.position_id if row.position_id is not None else f"order:{row.order_id}"].append(row)

        taker_rates = self._taker_fees.for_mode(mode)
        groups = sorted(
            (_fold_group(gid, grows, taker_rates) for gid, grows in by_group.items()),
            key=lambda g: (g.last_activity_at, g.group_id),
            reverse=True,
        )
        paired = [g for g in groups if g.price_pnl_usd is not None]
        fees = sum(g.fees_usd for g in groups)
        unmeasured_fees = sum(g.fees_unmeasured_usd for g in groups)
        price_pnl = sum(g.price_pnl_usd for g in paired if g.price_pnl_usd is not None)
        return FailedEntryFriction(
            period=label,
            since=lo,
            until=hi,
            orders=len(rows),
            groups=len(groups),
            paired_groups=len(paired),
            unpaired_groups=len(groups) - len(paired),
            fees_usd=fees,
            fees_unmeasured_usd=unmeasured_fees,
            unmeasured_fee_fills=sum(g.unmeasured_fee_fills for g in groups),
            unbounded_fee_fills=sum(g.unbounded_fee_fills for g in groups),
            paired_price_pnl_usd=price_pnl,
            net_usd=price_pnl - fees,
            net_bound_usd=price_pnl - fees - unmeasured_fees,
            items=groups[:_MAX_GROUPS],
        )
