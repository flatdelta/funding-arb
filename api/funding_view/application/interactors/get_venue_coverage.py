"""GetVenueCoverageInteractor - markets, prices and history collected per venue."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime

from api.funding_view.application.interactors.get_snapshot import GetFundingSnapshotInteractor
from api.funding_view.application.ports import MarkPricesPort
from api.funding_view.domain.coverage import MAX_RATE_AGE, VenueCoverage
from api.funding_view.domain.views import FundingSnapshotView
from shared.venues import try_descriptor_for


class GetVenueCoverageInteractor:
    def __init__(self, snapshot: GetFundingSnapshotInteractor, prices: MarkPricesPort) -> None:
        self._snapshot = snapshot
        self._prices = prices

    def execute(self, *, now: datetime | None = None) -> list[VenueCoverage]:
        views = self._snapshot.execute(now=now)
        anchor = now if now is not None else datetime.now(UTC)
        prices = self._prices.latest()

        by_venue: dict[str, list[FundingSnapshotView]] = defaultdict(list)
        for view in views:
            by_venue[view.exchange].append(view)

        out: list[VenueCoverage] = []
        for exchange, rates in sorted(by_venue.items()):
            current = [r for r in rates if anchor - r.timestamp <= MAX_RATE_AGE]
            descriptor = try_descriptor_for(exchange)
            oldest = min(r.first_timestamp for r in rates)
            out.append(
                VenueCoverage(
                    exchange=exchange,
                    is_dex=descriptor is not None and descriptor.is_dex,
                    markets=len(current),
                    priced=sum((exchange, r.symbol) in prices for r in current),
                    stopped=len(rates) - len(current),
                    last_sample=max(r.timestamp for r in rates),
                    history_hours=(anchor - oldest).total_seconds() / 3600,
                )
            )
        return out
