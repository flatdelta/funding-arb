"""DryRunFundingSimulator - models real exchange settlement behavior."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import structlog

from bot.application.ports.clock import Clock
from bot.application.ports.exchange_gateway import ExchangeGateway
from bot.application.ports.funding_interval_provider import FundingIntervalProvider
from bot.application.ports.position_repository import PositionRepository
from bot.application.ports.rate_repository import RateRepository
from bot.application.ports.settlement_prices import SettlementPriceSource
from bot.domain.value_objects.money import Money
from bot.domain.value_objects.symbol import Exchange, Symbol


logger = structlog.get_logger()


class DryRunFundingSimulator:
    """Computes settlement-based funding for open positions, seeds dry-run gateways."""

    def __init__(
        self,
        *,
        positions: PositionRepository,
        rates: RateRepository,
        gateways: dict[Exchange, ExchangeGateway],
        clock: Clock,
        settlement_prices: SettlementPriceSource | None = None,
        interval_provider: FundingIntervalProvider | None = None,
    ) -> None:
        self._positions = positions
        self._rates = rates
        self._gateways = gateways
        self._clock = clock
        self._interval_provider = interval_provider
        # Marks for pricing each settlement. None keeps the legacy entry-price
        # model - the backtester's parity tests and any caller without a price
        # history keep their exact old behaviour.
        self._settlement_prices = settlement_prices

    async def tick(self) -> None:
        open_positions = await self._positions.list_open()
        if not open_positions:
            return

        now = self._clock.now()

        for pos in open_positions:
            if (
                pos.opened_at is None or pos.long_leg is None or pos.short_leg is None
            ):  # pragma: no cover - half-open guard
                continue

            long_funding = await self._compute_leg_funding(
                symbol=pos.symbol,
                exchange=pos.pair.long_exchange,
                opened_at=pos.opened_at,
                now=now,
                signed_qty=pos.long_leg.quantity.value,
                entry_price=pos.long_leg.price.value,
            )
            short_funding = await self._compute_leg_funding(
                symbol=pos.symbol,
                exchange=pos.pair.short_exchange,
                opened_at=pos.opened_at,
                now=now,
                signed_qty=pos.short_leg.quantity.value,
                entry_price=pos.short_leg.price.value,
            )

            self._push_to_gateway(pos.pair.long_exchange, pos.symbol, long_funding)
            self._push_to_gateway(pos.pair.short_exchange, pos.symbol, short_funding)

            logger.debug(
                "dry_run_funding_simulated",
                symbol=str(pos.symbol),
                long_funding=str(long_funding.amount),
                short_funding=str(short_funding.amount),
                net=str((long_funding + short_funding).amount),
            )

    async def _compute_leg_funding(
        self,
        *,
        symbol: Symbol,
        exchange: Exchange,
        opened_at: datetime,
        now: datetime,
        signed_qty: Decimal,
        entry_price: Decimal,
    ) -> Money:
        lookback_days = max(1, int((now - opened_at).total_seconds() / 86400) + 2)
        series = await self._rates.get_series(
            symbol=symbol,
            exchange=exchange,
            until=now,
            lookback_days=lookback_days,
        )
        if series.is_empty:
            logger.warning(
                "funding_sim_empty_series",
                symbol=str(symbol),
                exchange=str(exchange),
                opened_at=opened_at.isoformat(),
                lookback_days=lookback_days,
            )
            return Money.zero()

        samples = series.samples
        cumulative = Decimal(0)
        settlements_count = 0
        mark_fallbacks = 0
        rates_used: list[tuple[datetime, Decimal, int]] = []
        venue_iv = await self._venue_interval(symbol, exchange)
        tape_iv_seen: set[int] = set()

        # Each sample is "active" from its timestamp until the next sample's
        # timestamp (or `now` for the last sample). Within that zone,
        # settlements occur on the grid defined by the sample's own
        # interval_hours.
        for i, sample in enumerate(samples):
            zone_start = max(sample.timestamp, opened_at)
            zone_end = samples[i + 1].timestamp if i + 1 < len(samples) else now

            if zone_start >= zone_end:
                continue

            iv = sample.rate.interval_hours
            rate_hourly = sample.rate.hourly
            tape_iv_seen.add(iv)
            # when we are charged: the cadence in force during this zone, not
            # the one in force now.
            is_open_zone = i == len(samples) - 1
            grid_iv = venue_iv if (venue_iv is not None and is_open_zone) else iv

            settlements = _settlement_times(zone_start, zone_end, grid_iv)
            for st in settlements:
                mark = self._settlement_prices.price_at(symbol, exchange, st) if self._settlement_prices else None
                if mark is None:
                    mark = entry_price
                    mark_fallbacks += 1
                payment = -signed_qty * mark * rate_hourly * Decimal(iv)
                cumulative += payment
                settlements_count += 1

            if settlements:
                rates_used.append((sample.timestamp, rate_hourly, grid_iv))

        first_rate = rates_used[0][1] if rates_used else Decimal(0)
        last_rate = rates_used[-1][1] if rates_used else Decimal(0)
        last_iv = rates_used[-1][2] if rates_used else 0
        if venue_iv is not None and tape_iv_seen - {venue_iv}:
            # The tape and the venue disagree about this symbol's cadence.
            logger.warning(
                "funding_sim_cadence_mismatch",
                symbol=str(symbol),
                exchange=str(exchange),
                venue_interval_h=venue_iv,
                tape_interval_h=sorted(tape_iv_seen),
            )

        logger.info(
            "funding_sim_leg",
            symbol=str(symbol),
            exchange=str(exchange),
            interval_h=last_iv,
            venue_interval_h=venue_iv,
            settlements_count=settlements_count,
            mark_fallbacks=mark_fallbacks,
            samples_count=len(samples),
            signed_qty=str(signed_qty),
            entry_price=str(entry_price),
            first_rate_hourly=str(first_rate),
            last_rate_hourly=str(last_rate),
            cumulative_usd=str(cumulative),
        )

        return Money(cumulative)

    async def _venue_interval(self, symbol: Symbol, exchange: Exchange) -> int | None:
        """The venue's real settlement spacing, or None to trust the tape."""
        if self._interval_provider is None:
            return None
        try:
            return await self._interval_provider.get(symbol, exchange)
        except Exception as exc:
            logger.warning(
                "funding_sim_interval_unavailable",
                symbol=str(symbol),
                exchange=str(exchange),
                error=f"{type(exc).__name__}: {exc}"[:200],
            )
            return None

    def _push_to_gateway(self, exchange: Exchange, symbol: Symbol, amount: Money) -> None:
        gw = self._gateways.get(exchange)
        setter = getattr(gw, "set_simulated_funding", None)
        if callable(setter):  # pragma: no cover - dry-run-only branch (live gateways lack the helper)
            setter(symbol, amount)


# Pure helpers


def _settlement_times(
    start: datetime,
    end: datetime,
    interval_h: int,
) -> list[datetime]:
    """UTC times T in (start, end] where T.hour is a multiple of interval_h and T.minute == T.second ==
    0.
    """
    if interval_h <= 0:
        return []

    anchor = start.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    out: list[datetime] = []
    t = anchor
    step = timedelta(hours=interval_h)
    while t <= end:
        if t > start:
            out.append(t)
        t += step
    return out
