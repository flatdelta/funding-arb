"""Per-venue capital and the movements between venues, for a simulated bot."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import orjson
from sqlalchemy import text

from api.api_platform.application.errors import ModeNotConfiguredError
from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from shared.venue_books import MOVEMENT_ADJUSTMENTS_SINCE_SQL, VENUE_CASH_SQL


_MOVEMENTS_SQL = text("""
SELECT id, idempotency_key, source_venue, dest_venue, currency, sent_usd, delivered_usd,
       hops, state, planned_at, arrives_at, settled_at, symbol
FROM simulated_transfers
WHERE planned_at >= :since
ORDER BY planned_at DESC
LIMIT :limit
""")


_IN_TRANSIT_SQL = text("""
SELECT coalesce(sum(delivered_usd), 0) FROM simulated_transfers
WHERE planned_at >= :since AND arrives_at > :at
""")


@dataclass(frozen=True, slots=True)
class VenueCapitalView:
    venue: str
    seed: Decimal
    price: Decimal  # closed legs: exit against entry
    funding: Decimal
    fees: Decimal
    transferred: Decimal  # net of the movements: out at once, in on arrival
    used_margin: Decimal
    equity: Decimal
    free: Decimal

    @property
    def realised(self) -> Decimal:
        """What its own legs booked since the epoch."""
        return self.price + self.funding - self.fees


@dataclass(frozen=True, slots=True)
class MovementView:
    id: str
    idempotency_key: str
    source_venue: str
    dest_venue: str
    currency: str
    sent: Decimal
    delivered: Decimal
    cost: Decimal  # what the rails took
    hops: int
    state: str
    planned_at: datetime
    arrives_at: datetime
    settled_at: datetime | None
    symbol: str | None


@dataclass(frozen=True, slots=True)
class CapitalSummary:
    epoch: datetime
    venues: tuple[VenueCapitalView, ...]
    in_transit: Decimal  # left one venue, not yet on the other

    @property
    def start(self) -> Decimal:
        return sum((v.seed for v in self.venues), Decimal(0))

    @property
    def transfer_cost(self) -> Decimal:
        """What the rails took. Money still on its way is not a cost."""
        return -sum((v.transferred for v in self.venues), Decimal(0)) - self.in_transit

    @property
    def result(self) -> Decimal:
        """Booked since the epoch. The price move of open positions is not in it."""
        return sum((v.realised for v in self.venues), Decimal(0)) - self.transfer_cost

    @property
    def total_equity(self) -> Decimal:
        return sum((v.equity for v in self.venues), Decimal(0))

    @property
    def total_used(self) -> Decimal:
        return sum((v.used_margin for v in self.venues), Decimal(0))


def _dec(value: object) -> Decimal:
    return Decimal(str(value or 0))


class SimulatedCapitalReader:
    """Reads a mode's simulated books. `available(mode)` is False for a mode that keeps no books -
    live's capital is real and lives elsewhere.
    """

    def __init__(self, registry: BotEngineRegistry, config_paths: Mapping[str, Path]) -> None:
        self._registry = registry
        self._paths = dict(config_paths)

    def _config(self, mode: str) -> dict:
        path = self._paths.get(mode)
        if path is None:
            raise ModeNotConfiguredError(f"bot mode {mode!r} is not configured on this API")
        try:
            payload = orjson.loads(path.read_bytes())
        except OSError, ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    def available(self, mode: str) -> bool:
        return bool(self._config(mode).get("dry_run_venue_balances"))

    def epoch(self, mode: str) -> datetime | None:
        raw = self._config(mode).get("dry_run_capital_epoch")
        return datetime.fromisoformat(str(raw)) if raw else None

    async def capital(self, mode: str) -> CapitalSummary:
        config = self._config(mode)
        seeds = {k: _dec(v) for k, v in (config.get("dry_run_venue_balances") or {}).items()}
        epoch = self.epoch(mode) or datetime.now(UTC)
        factory = self._registry.session_factory_for(mode)
        async with factory() as session:
            cash = {r.venue: r for r in (await session.execute(text(VENUE_CASH_SQL), {"since": epoch})).all()}
            # From the epoch, like the cash: a seed already holds what earlier transfers did.
            at = {"at": datetime.now(UTC), "since": epoch}
            moved = {
                r.venue: _dec(r.delta) for r in (await session.execute(text(MOVEMENT_ADJUSTMENTS_SINCE_SQL), at)).all()
            }
            in_transit = _dec(await session.scalar(_IN_TRANSIT_SQL, at))

        venues = []
        for venue in sorted(set(seeds) | set(cash) | set(moved)):
            row = cash.get(venue)
            price, funding, fees, used = (
                (_dec(row.realised_basis), _dec(row.funding), _dec(row.fees), _dec(row.used_margin))
                if row is not None
                else (Decimal(0),) * 4
            )
            equity = seeds.get(venue, Decimal(0)) + price + funding - fees + moved.get(venue, Decimal(0))
            venues.append(
                VenueCapitalView(
                    venue=venue,
                    seed=seeds.get(venue, Decimal(0)),
                    price=price,
                    funding=funding,
                    fees=fees,
                    transferred=moved.get(venue, Decimal(0)),
                    used_margin=used,
                    equity=equity,
                    free=equity - used,
                )
            )
        return CapitalSummary(epoch=epoch, venues=tuple(venues), in_transit=in_transit)

    async def movements(self, mode: str, *, since: datetime, limit: int) -> list[MovementView]:
        factory = self._registry.session_factory_for(mode)
        async with factory() as session:
            rows = (await session.execute(_MOVEMENTS_SQL, {"since": since, "limit": limit})).all()
        return [
            MovementView(
                id=r.id,
                idempotency_key=r.idempotency_key,
                source_venue=r.source_venue,
                dest_venue=r.dest_venue,
                currency=r.currency,
                sent=_dec(r.sent_usd),
                delivered=_dec(r.delivered_usd),
                cost=_dec(r.sent_usd) - _dec(r.delivered_usd),
                hops=int(r.hops),
                state=r.state,
                planned_at=r.planned_at,
                arrives_at=r.arrives_at,
                settled_at=r.settled_at,
                symbol=r.symbol,
            )
            for r in rows
        ]
