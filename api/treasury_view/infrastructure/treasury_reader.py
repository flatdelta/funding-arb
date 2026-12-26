"""SQL readers over the ``v_api_treasury_*`` contract views."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.treasury_view.domain.views import CapitalView, FundingIntentView, TransferView, VenueInfo


_TREASURY_MODE = "live"

_TRANSFERS_SQL = """
SELECT transfer_id, state, source_venue, dest_venue, currency,
       dst_currency, amount, observed_amount, fee, rail_kind,
       reason, created_at, updated_at,
       intent_key, intent_status, intent_outcome
FROM v_api_treasury_transfers
WHERE created_at >= :since
  AND (CAST(:state AS text) IS NULL OR state = :state)
ORDER BY created_at DESC
LIMIT :limit
"""

_INTENTS_SQL = """
SELECT idempotency_key, status, dest_venue, currency, amount,
       fees_total, reason, outcome, hops_total, hops_settled,
       stranded_at, stranded_amount, created_at, completed_at,
       ref, entry_symbol, entry_outcome, entry_position_id,
       entry_opened_at, entry_attempts, entry_last_rejection,
       entry_last_attempt_at
FROM v_api_treasury_funding_intents
WHERE created_at >= :since
  AND (CAST(:status AS text) IS NULL OR status = :status)
ORDER BY created_at DESC
LIMIT :limit
"""

# The newest snapshot of every (venue, currency), one index probe each. The
# table grows by about 760k rows a month and holds some 20 pairs, so a DISTINCT
# ON over all of it took seconds and kept slowing down.
_LATEST_CAPITAL_CTE = """
WITH RECURSIVE latest AS (
    (SELECT created_at, venue, currency, total, in_margin, protected_buffer,
            reserved, in_flight_out, reservable, degraded
     FROM v_api_treasury_capital
     ORDER BY venue DESC, currency DESC, created_at DESC
     LIMIT 1)
    UNION ALL
    SELECT n.*
    FROM latest AS prev
    CROSS JOIN LATERAL (
        SELECT created_at, venue, currency, total, in_margin, protected_buffer,
               reserved, in_flight_out, reservable, degraded
        FROM v_api_treasury_capital AS c
        WHERE (c.venue, c.currency) < (prev.venue, prev.currency)
        ORDER BY c.venue DESC, c.currency DESC, c.created_at DESC
        LIMIT 1
    ) AS n
)
"""

_CAPITAL_LATEST_SQL = f"{_LATEST_CAPITAL_CTE} SELECT * FROM latest ORDER BY venue, currency"  # noqa: S608 - constants only

# Every venue id the data actually mentions - capital rows plus both sides of
# every transfer. Derived, not hardcoded: a newly onboarded exchange appears
# here with zero code changes.
_VENUES_SQL = f"""
{_LATEST_CAPITAL_CTE}
SELECT venue FROM latest
UNION
SELECT source_venue FROM v_api_treasury_transfers
UNION
SELECT dest_venue FROM v_api_treasury_transfers
"""  # noqa: S608 - constants only

# The only ids that NEED a human name - our own wallets. Everything else is an
# exchange whose id is its name.
_WALLET_LABELS = {
    "self": "Own wallet (Arbitrum)",
    "self_l1": "Own wallet (Ethereum L1)",
}

_CAPITAL_HISTORY_SQL = """
SELECT created_at, venue, currency, total, in_margin, protected_buffer,
       reserved, in_flight_out, reservable, degraded
FROM v_api_treasury_capital
WHERE created_at >= :since
  AND (CAST(:venue AS text) IS NULL OR venue = :venue)
ORDER BY created_at ASC
"""


def _dec(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


class TreasuryReader:
    def __init__(self, registry: BotEngineRegistry) -> None:
        self._registry = registry

    def available(self) -> bool:
        return _TREASURY_MODE in self._registry.known_modes()

    async def list_transfers(self, *, since: datetime, state: str | None, limit: int) -> list[TransferView]:
        rows = await self._fetch(_TRANSFERS_SQL, {"since": since, "state": state, "limit": limit})
        return [
            TransferView(
                transfer_id=r.transfer_id,
                state=r.state,
                source_venue=r.source_venue,
                dest_venue=r.dest_venue,
                currency=r.currency,
                dst_currency=r.dst_currency,
                amount=_dec(r.amount),
                amount_received=(_dec(r.observed_amount) if r.observed_amount is not None else None),
                fee=(_dec(r.fee) if r.fee is not None else None),
                rail_kind=r.rail_kind,
                reason=r.reason,
                created_at=r.created_at,
                updated_at=r.updated_at,
                intent_key=r.intent_key,
                intent_status=r.intent_status,
                intent_outcome=r.intent_outcome,
            )
            for r in rows
        ]

    async def list_intents(self, *, since: datetime, status: str | None, limit: int) -> list[FundingIntentView]:
        rows = await self._fetch(_INTENTS_SQL, {"since": since, "status": status, "limit": limit})
        return [
            FundingIntentView(
                idempotency_key=r.idempotency_key,
                status=r.status,
                dest_venue=r.dest_venue,
                currency=r.currency,
                amount=_dec(r.amount),
                fees_total=(_dec(r.fees_total) if r.fees_total is not None else None),
                reason=r.reason,
                outcome=r.outcome,
                hops_total=int(r.hops_total or 0),
                hops_settled=int(r.hops_settled or 0),
                stranded_at=r.stranded_at,
                stranded_amount=(_dec(r.stranded_amount) if r.stranded_amount is not None else None),
                created_at=r.created_at,
                completed_at=r.completed_at,
                ref=r.ref,
                entry_symbol=r.entry_symbol,
                entry_outcome=r.entry_outcome,
                entry_position_id=r.entry_position_id,
                entry_opened_at=r.entry_opened_at,
                entry_attempts=int(r.entry_attempts or 0),
                entry_last_rejection=r.entry_last_rejection,
                entry_last_attempt_at=r.entry_last_attempt_at,
            )
            for r in rows
        ]

    async def venue_dictionary(self) -> list[VenueInfo]:
        rows = await self._fetch(_VENUES_SQL, {})
        out = []
        for r in rows:
            venue = str(r.venue)
            label = _WALLET_LABELS.get(venue)
            out.append(
                VenueInfo(
                    venue=venue,
                    display_name=label if label is not None else venue,
                    kind="own_wallet" if label is not None else "exchange",
                )
            )
        return sorted(out, key=lambda v: v.venue)

    async def latest_capital(self) -> list[CapitalView]:
        rows = await self._fetch(_CAPITAL_LATEST_SQL, {})
        return [self._capital(r) for r in rows]

    async def capital_history(self, *, since: datetime, venue: str | None) -> list[CapitalView]:
        rows = await self._fetch(_CAPITAL_HISTORY_SQL, {"since": since, "venue": venue})
        return [self._capital(r) for r in rows]

    @staticmethod
    def _capital(r: Any) -> CapitalView:
        return CapitalView(
            created_at=r.created_at,
            venue=r.venue,
            currency=r.currency,
            total=_dec(r.total),
            in_margin=_dec(r.in_margin),
            protected_buffer=_dec(r.protected_buffer),
            reserved=_dec(r.reserved),
            in_flight_out=_dec(r.in_flight_out),
            reservable=_dec(r.reservable),
            degraded=bool(r.degraded),
        )

    async def _fetch(self, sql: str, params: dict) -> list[Any]:
        session_factory = self._registry.session_factory_for(_TREASURY_MODE)
        async with session_factory() as session:
            result = await session.execute(text(sql), params)
            return list(result.fetchall())
