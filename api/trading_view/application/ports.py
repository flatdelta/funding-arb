"""Reader ports for trading_view (hard review #9)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Protocol

from api.trading_view.domain.views import (
    EntryRejectionGroup,
    MirrorComparisonRow,
    OpenPositionView,
    OrphanOrderRow,
    TradeView,
)


class PositionsPort(Protocol):
    async def list_open(self, mode: str) -> list[OpenPositionView]: ...
    async def get_by_id(self, mode: str, position_id: str) -> OpenPositionView | None: ...


class TradesPort(Protocol):
    async def list_since(
        self,
        mode: str,
        since: datetime,
        *,
        until: datetime | None = ...,
        symbol: str | None = ...,
        long_exchange: str | None = ...,
        short_exchange: str | None = ...,
        close_reason: str | None = ...,
        limit: int = ...,
        offset: int = ...,
    ) -> list[TradeView]: ...
    async def count_since(
        self,
        mode: str,
        since: datetime,
        *,
        until: datetime | None = ...,
        symbol: str | None = ...,
        long_exchange: str | None = ...,
        short_exchange: str | None = ...,
        close_reason: str | None = ...,
    ) -> int: ...
    async def realized_pnl_until(self, mode: str, until: datetime) -> float: ...


class InitialCapitalPort(Protocol):
    def for_mode(self, mode: str) -> float | None: ...


class TakerFeesPort(Protocol):
    """The taker rate a bot was configured to pay, per venue."""

    def for_mode(self, mode: str) -> Mapping[str, float]: ...


class OrphanOrdersPort(Protocol):
    """Filled orders with no surviving position row."""

    async def list_orphans(
        self,
        mode: str,
        *,
        since: datetime,
        until: datetime,
        settled_before: datetime,
    ) -> list[OrphanOrderRow]: ...


class EntryRejectionsPort(Protocol):
    """The engine's journal of refused entries. ``None``: the database has no such view yet."""

    async def list_groups(self, mode: str, *, since: datetime) -> list[EntryRejectionGroup] | None: ...


class ComparisonsPort(Protocol):
    """Shadow comparison rows over the published view."""

    async def list_closed(
        self,
        mode: str,
        *,
        since: datetime,
        until: datetime,
        limit: int = ...,
    ) -> list[MirrorComparisonRow]: ...

    async def state_counts(self, mode: str) -> tuple[int, int, int]: ...
