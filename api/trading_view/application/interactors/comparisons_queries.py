"""The aggregate decomposes the live-vs-sim realized gap over MEASURABLE rows only - quality clean, not
late, every axis present - using the same shared math the recorder wrote the rows with. Excluded
rows are counted by their own bucket: an unmeasured axis dilutes nothing and hides nothing.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from api.trading_view.application.interactors.trades_queries import _resolve_bounds
from api.trading_view.application.ports import ComparisonsPort
from api.trading_view.domain.views import MirrorComparisonRow, MirrorComparisonsAggregate
from shared.mirror_deltas import decompose_realized_gap


def _measurable(r: MirrorComparisonRow) -> bool:
    return (
        r.quality is None
        and not r.late
        and r.delta_fill_open_long_usd is not None
        and r.delta_fill_open_short_usd is not None
        and r.delta_fill_close_long_usd is not None
        and r.delta_fill_close_short_usd is not None
        and r.delta_funding_usd is not None
        and r.delta_fees_usd is not None
        and r.live_realized_usd is not None
        and r.sim_realized_usd is not None
    )


class GetComparisonsInteractor:
    def __init__(self, reader: ComparisonsPort) -> None:
        self._reader = reader

    async def execute(
        self,
        mode: str,
        *,
        period: str = "30d",
        since: datetime | None = None,
        until: datetime | None = None,
        now: datetime | None = None,
    ) -> MirrorComparisonsAggregate:
        anchor = now if now is not None else datetime.now(UTC)
        label, lo, hi = _resolve_bounds(period=period, since=since, until=until, anchor=anchor)
        rows = await self._reader.list_closed(mode, since=lo, until=hi)
        open_mirrors, skipped, unquotable = await self._reader.state_counts(mode)

        gap = fills = funding = fees = residual = Decimal(0)
        measured = 0
        for r in rows:
            if not _measurable(r):
                continue
            assert r.live_realized_usd is not None and r.sim_realized_usd is not None  # _measurable
            d = decompose_realized_gap(
                live_realized=r.live_realized_usd,
                sim_realized=r.sim_realized_usd,
                fill_open_long=r.delta_fill_open_long_usd or Decimal(0),
                fill_open_short=r.delta_fill_open_short_usd or Decimal(0),
                fill_close_long=r.delta_fill_close_long_usd or Decimal(0),
                fill_close_short=r.delta_fill_close_short_usd or Decimal(0),
                d_funding=r.delta_funding_usd or Decimal(0),
                d_fees=r.delta_fees_usd or Decimal(0),
            )
            measured += 1
            gap += d.realized_gap_usd
            fills += d.fill_open_usd + d.fill_close_usd
            funding += d.funding_usd
            fees += d.fees_usd
            residual += d.residual_usd

        return MirrorComparisonsAggregate(
            period=label,
            since=lo,
            until=hi,
            closed_total=len(rows),
            measured=measured,
            late_excluded=sum(1 for r in rows if r.late),
            quality_excluded=sum(1 for r in rows if r.quality is not None),
            open_mirrors=open_mirrors,
            counterfactual_skipped=skipped,
            unquotable_total=unquotable,
            realized_gap_usd=gap,
            fills_usd=fills,
            funding_usd=funding,
            fees_usd=fees,
            residual_usd=residual,
            items=rows,
        )
