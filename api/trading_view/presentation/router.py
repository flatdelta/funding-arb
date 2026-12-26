"""trading_view HTTP router - positions, trades, PnL, scoped per bot mode."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Query

from api.api_platform.application.errors import ValidationFailedError
from api.api_platform.infrastructure.engine_registry import BotEngineRegistry
from api.api_platform.presentation.mode_resolver import resolve_bot_mode
from api.trading_view.application.interactors.comparisons_queries import GetComparisonsInteractor
from api.trading_view.application.interactors.friction_queries import GetFailedEntryFrictionInteractor
from api.trading_view.application.interactors.positions_queries import (
    GetOpenPositionsInteractor,
    GetPositionInteractor,
)
from api.trading_view.application.interactors.rejections_queries import GetEntryRejectionsInteractor
from api.trading_view.application.interactors.trades_queries import (
    GetPnLDailyInteractor,
    GetPnLSummaryInteractor,
    ListTradesInteractor,
)
from api.trading_view.presentation.dtos import (
    CLOSE_REASONS,
    CloseReasonsResponse,
    EntryRejectionsResponse,
    FailedEntryFrictionResponse,
    MirrorComparisonsResponse,
    OpenPositionItem,
    OpenPositionsResponse,
    PnLDailyResponse,
    PnLSummaryResponse,
    TradeItem,
    TradesResponse,
)


# Routes are mounted under /api/v1/bots/{mode}/... so a single API instance can
# serve all running bots (live/dry_run/testnet). The ``mode`` segment is
# validated against the engine registry on every request - unknown or
# unconfigured modes return 404 (mode_not_configured).
trading_router = APIRouter(prefix="/api/v1/bots/{mode}", tags=["trading"])


# Positions


@trading_router.get("/positions/open", response_model=OpenPositionsResponse)
@inject
async def get_open_positions(
    mode: str,
    interactor: FromDishka[GetOpenPositionsInteractor],
    registry: FromDishka[BotEngineRegistry],
) -> OpenPositionsResponse:
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    aggregate = await interactor.execute(bot_mode)
    return OpenPositionsResponse.from_aggregate(aggregate)


@trading_router.get("/positions/{position_id}", response_model=OpenPositionItem)
@inject
async def get_position(
    mode: str,
    position_id: str,
    interactor: FromDishka[GetPositionInteractor],
    registry: FromDishka[BotEngineRegistry],
) -> OpenPositionItem:
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    view = await interactor.execute(bot_mode, position_id)
    return OpenPositionItem.from_view(view)


# Trades


_DEFAULT_TRADE_LOOKBACK_DAYS = 30


@trading_router.get("/trades", response_model=TradesResponse)
@inject
async def list_trades(
    mode: str,
    interactor: FromDishka[ListTradesInteractor],
    registry: FromDishka[BotEngineRegistry],
    since: Annotated[
        datetime | None,
        Query(description="Inclusive lower bound on closed_at (ISO-8601). Defaults to 30 days back."),
    ] = None,
    until: Annotated[
        datetime | None,
        Query(description="EXCLUSIVE upper bound on closed_at (ISO-8601), symmetric to `since`."),
    ] = None,
    symbol: Annotated[
        str | None,
        Query(
            description=("Case-insensitive substring match - e.g. 'BTC' matches BTCUSDT, BTCUSD, BTCBUSD, ..."),
        ),
    ] = None,
    long_exchange: Annotated[str | None, Query()] = None,
    short_exchange: Annotated[str | None, Query()] = None,
    close_reason: Annotated[
        str | None,
        Query(
            description=(
                "Canonical values exposed at /api/v1/bots/{mode}/trades/close-reasons. "
                "Accepted as free string so new enum values land without breaking older consumers."
            ),
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TradesResponse:
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    cutoff = since if since is not None else datetime.now(UTC) - timedelta(days=_DEFAULT_TRADE_LOOKBACK_DAYS)
    if until is not None and cutoff >= until:
        raise ValidationFailedError(
            "empty range: since (default: 30 days back when omitted) must be strictly before until"
        )
    page = await interactor.execute(
        bot_mode,
        since=cutoff,
        until=until,
        symbol=symbol,
        long_exchange=long_exchange,
        short_exchange=short_exchange,
        close_reason=close_reason,
        limit=limit,
        offset=offset,
    )
    return TradesResponse(
        items=[TradeItem.from_view(t) for t in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
        equity_usd=page.equity_usd,
    )


# PnL summary + daily


_VALID_PERIODS = frozenset({"today", "7d", "30d", "90d", "all"})

# Custom /pnl/daily windows are bounded: a chart with >3 years of daily buckets
# is noise, and an unbounded range invites accidental epoch-wide gap-fills (the
# reason period=all special-cases its lower bound).
_MAX_DAILY_RANGE = timedelta(days=1100)

_PERIOD_QUERY = Query(
    description=(
        "Named window, one of: today, 7d, 30d, 90d, all. Defaults to 30d. Mutually exclusive with since/until - passing both is a 422."
    ),
)
_SINCE_QUERY = Query(
    description=("Custom window: inclusive lower bound (ISO-8601). Requires `until`; excludes `period`."),
)
_UNTIL_QUERY = Query(
    description=("Custom window: EXCLUSIVE upper bound (ISO-8601). Requires `since`; excludes `period`."),
)


def _validated_pnl_args(
    period: str | None,
    since: datetime | None,
    until: datetime | None,
) -> tuple[str, datetime | None, datetime | None]:
    """Shared 422 gate for /pnl/summary and /pnl/daily."""
    explicit = since is not None or until is not None
    if explicit:
        if period is not None:
            raise ValidationFailedError("pass either period or since/until, not both")
        if since is None or until is None:
            raise ValidationFailedError("custom range needs both since and until")
        if since >= until:
            raise ValidationFailedError("since must be strictly before until")
        return "30d", since, until
    resolved = period if period is not None else "30d"
    if resolved not in _VALID_PERIODS:
        raise ValidationFailedError(f"period must be one of: {sorted(_VALID_PERIODS)}")
    return resolved, None, None


@trading_router.get("/trades/close-reasons", response_model=CloseReasonsResponse, tags=["trading"])
@inject
async def list_close_reasons(
    mode: str,
    registry: FromDishka[BotEngineRegistry],
) -> CloseReasonsResponse:
    """Static enum - same value for every mode, scoped under the mode prefix purely to keep the URL
    hierarchy uniform with the other per-bot routes.
    """
    resolve_bot_mode(mode, registry.known_modes())
    return CloseReasonsResponse(reasons=sorted(CLOSE_REASONS))


@trading_router.get(
    "/trades/failed-entry-friction",
    response_model=FailedEntryFrictionResponse,
    tags=["trading"],
)
@inject
async def get_failed_entry_friction(
    mode: str,
    interactor: FromDishka[GetFailedEntryFrictionInteractor],
    registry: FromDishka[BotEngineRegistry],
    period: Annotated[str | None, _PERIOD_QUERY] = None,
    since: Annotated[datetime | None, _SINCE_QUERY] = None,
    until: Annotated[datetime | None, _UNTIL_QUERY] = None,
) -> FailedEntryFrictionResponse:
    """Cost of aborted opens - filled orders whose position row never survived. Invisible in
    position-summed PnL; reported here so the number is watchable.
    """
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    resolved, lo, hi = _validated_pnl_args(period, since, until)
    aggregate = await interactor.execute(bot_mode, period=resolved, since=lo, until=hi)
    return FailedEntryFrictionResponse.from_aggregate(aggregate)


@trading_router.get("/entry-rejections", response_model=EntryRejectionsResponse, tags=["trading"])
@inject
async def get_entry_rejections(
    mode: str,
    interactor: FromDishka[GetEntryRejectionsInteractor],
    registry: FromDishka[BotEngineRegistry],
    days: Annotated[int, Query(ge=1, le=30, description="How far back to look.")] = 7,
) -> EntryRejectionsResponse:
    """What the engine refused to open and why, one item per pair of venues and reason, the latest
    first. `/entry-scan` has the last scan only.
    """
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    return EntryRejectionsResponse.from_view(await interactor.execute(bot_mode, days=days))


@trading_router.get("/comparisons", response_model=MirrorComparisonsResponse, tags=["trading"])
@inject
async def get_comparisons(
    mode: str,
    interactor: FromDishka[GetComparisonsInteractor],
    registry: FromDishka[BotEngineRegistry],
    period: Annotated[str | None, _PERIOD_QUERY] = None,
    since: Annotated[datetime | None, _SINCE_QUERY] = None,
    until: Annotated[datetime | None, _UNTIL_QUERY] = None,
) -> MirrorComparisonsResponse:
    """Shadow comparison records: what reality cost against the simulator's belief, per closed live
    trade. Meaningful for the shadow mode; other modes answer with empty tables.
    """
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    resolved, lo, hi = _validated_pnl_args(period, since, until)
    aggregate = await interactor.execute(bot_mode, period=resolved, since=lo, until=hi)
    return MirrorComparisonsResponse.from_aggregate(aggregate)


@trading_router.get("/pnl/summary", response_model=PnLSummaryResponse)
@inject
async def get_pnl_summary(
    mode: str,
    interactor: FromDishka[GetPnLSummaryInteractor],
    registry: FromDishka[BotEngineRegistry],
    period: Annotated[str | None, _PERIOD_QUERY] = None,
    since: Annotated[datetime | None, _SINCE_QUERY] = None,
    until: Annotated[datetime | None, _UNTIL_QUERY] = None,
) -> PnLSummaryResponse:
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    resolved, lo, hi = _validated_pnl_args(period, since, until)
    aggregate = await interactor.execute(bot_mode, period=resolved, since=lo, until=hi)
    return PnLSummaryResponse.from_aggregate(aggregate)


@trading_router.get("/pnl/daily", response_model=PnLDailyResponse)
@inject
async def get_pnl_daily(
    mode: str,
    interactor: FromDishka[GetPnLDailyInteractor],
    registry: FromDishka[BotEngineRegistry],
    period: Annotated[str | None, _PERIOD_QUERY] = None,
    since: Annotated[datetime | None, _SINCE_QUERY] = None,
    until: Annotated[datetime | None, _UNTIL_QUERY] = None,
) -> PnLDailyResponse:
    bot_mode = resolve_bot_mode(mode, registry.known_modes())
    resolved, lo, hi = _validated_pnl_args(period, since, until)
    if lo is not None and hi is not None and hi - lo > _MAX_DAILY_RANGE:
        raise ValidationFailedError(f"custom range too wide for daily buckets (max {_MAX_DAILY_RANGE.days} days)")
    aggregate = await interactor.execute(bot_mode, period=resolved, since=lo, until=hi)
    return PnLDailyResponse.from_aggregate(aggregate)
