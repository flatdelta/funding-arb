"""SqlAlchemyTransferRepository - persistence for the TransferLedger."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from typing import TypeVar

from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from treasury.domain.transfer import (
    InsufficientReservableError,
    Transfer,
    TransferNotFoundError,
    TransferState,
)
from treasury.infrastructure.persistence.models.transfer_model import (
    TransferEventRow,
    TransferRow,
)


_SERIALIZATION_FAILURE = "40001"
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class PersistedEvent:
    """A row from the event log, as returned to callers (audit / recovery)."""

    seq: int
    type: str
    occurred_at: datetime
    payload: dict


def _event_payload(event: object) -> dict:
    """JSON-safe payload: drop columns stored separately, stringify Decimals."""
    return {
        k: (str(v) if isinstance(v, Decimal) else v)
        for k, v in asdict(event).items()  # type: ignore[call-overload]
        if k not in ("transfer_id", "occurred_at")
    }


class SqlAlchemyTransferRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        max_retries: int = 5,
    ) -> None:
        self._session_factory = session_factory
        self._max_retries = max_retries

    # -- commands ---------------------------------------------------------- #
    async def reserve(
        self,
        *,
        transfer_id: str,
        idempotency_key: str,
        source_venue: str,
        dest_venue: str,
        amount: Decimal,
        currency: str,
        reason: str,
        reservable_limit: Decimal,
        at: datetime,
        dst_currency: str = "",
        rail_kind: str = "withdraw",
        predecessor_transfer_id: str | None = None,
        chain_id: str | None = None,
    ) -> Transfer:
        async def _work(session: AsyncSession) -> Transfer:
            existing = await self._get_by_key(session, idempotency_key)
            if existing is not None:
                return existing  # idempotent replay - no second reservation
            # Chain-hop transfers (those with a predecessor) do not count
            # toward the reservable limit yet - their predecessor will SETTLE
            # more funds onto the source venue before they're dispatchable, so
            # gating them on the source's *current* reservable would
            # over-reject.
            if predecessor_transfer_id is None:
                reserved = await self._reserved_sum(session, source_venue, currency)
                if reserved + amount > reservable_limit:
                    raise InsufficientReservableError(
                        f"{source_venue}/{currency}: reserved {reserved} + {amount} exceeds reservable {reservable_limit}"
                    )
            transfer = Transfer.reserve(
                transfer_id=transfer_id,
                idempotency_key=idempotency_key,
                source_venue=source_venue,
                dest_venue=dest_venue,
                amount=amount,
                currency=currency,
                reason=reason,
                at=at,
                dst_currency=dst_currency,
                rail_kind=rail_kind,
                predecessor_transfer_id=predecessor_transfer_id,
                chain_id=chain_id,
            )
            session.add(
                TransferRow(
                    transfer_id=transfer_id,
                    idempotency_key=idempotency_key,
                    source_venue=source_venue,
                    dest_venue=dest_venue,
                    currency=currency,
                    dst_currency=transfer.dst_currency,
                    rail_kind=rail_kind,
                    amount=amount,
                    state=transfer.state.value,
                    reason=reason,
                    predecessor_transfer_id=predecessor_transfer_id,
                    chain_id=chain_id,
                    rail_ref=None,
                    observed_amount=None,
                    fee=None,
                    created_at=at,
                    updated_at=at,
                )
            )
            await self._persist_events(session, transfer)
            return transfer

        return await self._run_serializable(_work)

    async def dispatch(self, transfer_id: str, *, rail_ref: str, at: datetime) -> Transfer:
        return await self._transition(transfer_id, lambda t: t.mark_dispatched(rail_ref=rail_ref, at=at), at)

    async def settle(self, transfer_id: str, *, observed_amount: Decimal, fee: Decimal, at: datetime) -> Transfer:
        return await self._transition(
            transfer_id, lambda t: t.mark_settled(observed_amount=observed_amount, fee=fee, at=at), at
        )

    async def fail(self, transfer_id: str, *, reason: str, at: datetime) -> Transfer:
        return await self._transition(transfer_id, lambda t: t.mark_failed(reason=reason, at=at), at)

    async def freeze(self, transfer_id: str, *, reason: str, at: datetime) -> Transfer:
        return await self._transition(transfer_id, lambda t: t.mark_frozen(reason=reason, at=at), at)

    async def release(self, transfer_id: str, *, at: datetime) -> Transfer:
        return await self._transition(transfer_id, lambda t: t.release(at=at), at)

    async def resize(self, transfer_id: str, *, amount: Decimal, at: datetime) -> Transfer:
        return await self._transition(transfer_id, lambda t: t.resize_to(amount), at)

    # -- queries ----------------------------------------------------------- #
    async def get(self, transfer_id: str) -> Transfer | None:
        async with self._session_factory() as session:
            row = await session.get(TransferRow, transfer_id)
            return self._rehydrate(row) if row is not None else None

    async def has_active_inbound(self, dest_venue: str) -> bool:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(TransferRow.transfer_id)
                    .where(TransferRow.dest_venue == dest_venue)
                    .where(TransferRow.state.in_(("reserved", "in_flight")))
                    .limit(1)
                )
            ).first()
            return row is not None

    async def reserved_total(self, source_venue: str, currency: str) -> Decimal:
        async with self._session_factory() as session:
            return await self._reserved_sum(session, source_venue, currency)

    async def find_blocked_by(self, predecessor_transfer_id: str) -> list[Transfer]:
        """Return all transfers waiting on this predecessor - used by the rail-event handler to
        dispatch the next hop on confirmation. Filters to RESERVED state (already-dispatched chained
        hops are not "blocked"; failed/released also irrelevant).
        """
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(TransferRow)
                        .where(TransferRow.predecessor_transfer_id == predecessor_transfer_id)
                        .where(TransferRow.state == "reserved")
                    )
                )
                .scalars()
                .all()
            )
            return [self._rehydrate(r) for r in rows]

    async def find_stuck_chained_reservations(self, cutoff: datetime) -> list[Transfer]:
        """5b.10: chain reaper query."""
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(TransferRow)
                        .where(TransferRow.predecessor_transfer_id.is_not(None))
                        .where(TransferRow.state == "reserved")
                        .where(TransferRow.created_at < cutoff)
                        .order_by(TransferRow.created_at.asc())
                    )
                )
                .scalars()
                .all()
            )
            return [self._rehydrate(r) for r in rows]

    async def load_events(self, transfer_id: str) -> list[PersistedEvent]:
        async with self._session_factory() as session:
            rows = (
                (
                    await session.execute(
                        select(TransferEventRow)
                        .where(TransferEventRow.transfer_id == transfer_id)
                        .order_by(TransferEventRow.seq)
                    )
                )
                .scalars()
                .all()
            )
            return [PersistedEvent(seq=r.seq, type=r.type, occurred_at=r.occurred_at, payload=r.payload) for r in rows]

    # -- internals --------------------------------------------------------- #
    async def _transition(self, transfer_id: str, op: Callable[[Transfer], None], at: datetime) -> Transfer:
        async def _work(session: AsyncSession) -> Transfer:
            row = await session.get(TransferRow, transfer_id)
            if row is None:
                raise TransferNotFoundError(transfer_id)
            transfer = self._rehydrate(row)
            op(transfer)  # domain transition; raises IllegalTransitionError if illegal
            row.state = transfer.state.value
            # amount is immutable except for the chain-hop resize (a RESERVED
            # successor shrunk to what its predecessor delivered).
            row.amount = transfer.amount
            row.rail_ref = transfer.rail_ref
            row.observed_amount = transfer.observed_amount
            row.fee = transfer.fee
            row.updated_at = at
            await self._persist_events(session, transfer)
            return transfer

        return await self._run_serializable(_work)

    async def _run_serializable(self, work: Callable[[AsyncSession], Awaitable[_T]]) -> _T:
        for attempt in range(self._max_retries):
            session = self._session_factory()
            try:
                result = await work(session)
                await session.commit()
                return result
            except DBAPIError as exc:
                await session.rollback()
                if self._is_serialization_failure(exc) and attempt < self._max_retries - 1:
                    continue
                raise
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()
        raise RuntimeError("retry loop exhausted without result")  # pragma: no cover - guarded by range

    async def _persist_events(self, session: AsyncSession, transfer: Transfer) -> None:
        events = transfer.pull_events()
        if not events:  # pragma: no cover - every command emits at least one event
            return
        max_seq = (
            await session.execute(
                select(func.coalesce(func.max(TransferEventRow.seq), -1)).where(
                    TransferEventRow.transfer_id == transfer.transfer_id
                )
            )
        ).scalar_one()
        next_seq = int(max_seq) + 1
        for event in events:
            session.add(
                TransferEventRow(
                    transfer_id=transfer.transfer_id,
                    seq=next_seq,
                    type=type(event).__name__,
                    # schema_version is written but not read back - there is no
                    # upcaster on load (hard review, minor cluster). It is a
                    # latent versioning hook: the first event-payload migration
                    # must add a read-side upcast keyed on this column before
                    # bumping the value here, or old rows will deserialize wrong.
                    schema_version=1,
                    payload=_event_payload(event),
                    occurred_at=event.occurred_at,
                    trace_id=getattr(event, "trace_id", None),
                )
            )
            next_seq += 1

    async def _reserved_sum(self, session: AsyncSession, source_venue: str, currency: str) -> Decimal:
        total = (
            await session.execute(
                select(func.coalesce(func.sum(TransferRow.amount), 0)).where(
                    TransferRow.source_venue == source_venue,
                    TransferRow.currency == currency,
                    TransferRow.state == TransferState.RESERVED.value,
                )
            )
        ).scalar_one()
        return Decimal(str(total))

    async def _get_by_key(self, session: AsyncSession, idempotency_key: str) -> Transfer | None:
        row = (
            await session.execute(select(TransferRow).where(TransferRow.idempotency_key == idempotency_key))
        ).scalar_one_or_none()
        return self._rehydrate(row) if row is not None else None

    @staticmethod
    def _rehydrate(row: TransferRow) -> Transfer:
        return Transfer.rehydrate(
            transfer_id=row.transfer_id,
            idempotency_key=row.idempotency_key,
            source_venue=row.source_venue,
            dest_venue=row.dest_venue,
            amount=row.amount,
            currency=row.currency,
            reason=row.reason,
            state=TransferState(row.state),
            rail_ref=row.rail_ref,
            observed_amount=row.observed_amount,
            fee=row.fee,
            dst_currency=row.dst_currency,
            rail_kind=row.rail_kind,
            predecessor_transfer_id=row.predecessor_transfer_id,
            chain_id=row.chain_id,
        )

    @staticmethod
    def _is_serialization_failure(exc: DBAPIError) -> bool:
        orig = getattr(exc, "orig", None)
        code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
        return code == _SERIALIZATION_FAILURE
