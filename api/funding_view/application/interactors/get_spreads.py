"""GetSpreadsInteractor - the widest funding spread per symbol, right now."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from api.funding_view.application.interactors.get_snapshot import GetFundingSnapshotInteractor
from api.funding_view.application.ports import EngineRulesPort, MarkPricesPort
from api.funding_view.domain.spreads import SpreadsReport, VenueRate, prices_disagree, widest_spread
from shared.venues import try_descriptor_for


# The daemon samples funding every 15 minutes. A rate that missed three cycles
# belongs to a delisted market or a venue that stopped answering.
_MAX_RATE_AGE = timedelta(minutes=45)


class GetSpreadsInteractor:
    def __init__(
        self,
        snapshot: GetFundingSnapshotInteractor,
        prices: MarkPricesPort,
        rules: EngineRulesPort,
    ) -> None:
        self._snapshot = snapshot
        self._prices = prices
        self._rules = rules

    def execute(
        self,
        exchanges: Iterable[str] | None = None,
        *,
        dex_to_cex_only: bool = False,
        now: datetime | None = None,
    ) -> SpreadsReport:
        views = self._snapshot.execute(now=now)
        anchor = now if now is not None else datetime.now(UTC)
        fresh = [v for v in views if anchor - v.timestamp <= _MAX_RATE_AGE]
        prices = self._prices.latest()
        rules = self._rules.current()
        wanted = frozenset(exchanges) if exchanges else None

        by_symbol: dict[str, list[VenueRate]] = defaultdict(list)
        for v in fresh:
            if wanted is not None and v.exchange not in wanted:
                continue
            descriptor = try_descriptor_for(v.exchange)
            listed_fee = float(descriptor.default_taker_fee) if descriptor is not None else None
            by_symbol[v.symbol].append(
                VenueRate(
                    exchange=v.exchange,
                    is_dex=descriptor is not None and descriptor.is_dex,
                    rate_8h=v.rate_8h,
                    avg_rate_8h=v.avg_rate_8h,
                    interval_hours=v.interval_hours,
                    price=prices.get((v.exchange, v.symbol)),
                    taker_fee=rules.taker_fees.get(v.exchange, listed_fee),
                    timestamp=v.timestamp,
                )
            )

        candidates = (
            widest_spread(symbol, rates, dex_to_cex_only=dex_to_cex_only) for symbol, rates in by_symbol.items()
        )
        rows = sorted((r for r in candidates if r is not None), key=lambda r: (-r.spread_8h, r.symbol))
        oldest = min((v.first_timestamp for v in views), default=None)
        return SpreadsReport(
            rows=tuple(rows),
            exchanges=tuple(sorted({v.exchange for v in fresh})),
            updated_at=max((v.timestamp for v in fresh), default=None),
            history_hours=(anchor - oldest).total_seconds() / 3600 if oldest is not None else 0.0,
            required_history_hours=rules.min_rate_history_hours,
            stale_rates=len(views) - len(fresh),
            price_mismatches=sum(prices_disagree(rates) for rates in by_symbol.values()),
        )
