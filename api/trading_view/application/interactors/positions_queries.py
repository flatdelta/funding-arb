from __future__ import annotations

from api.api_platform.application.errors import EntityNotFoundError
from api.trading_view.application.equity import compute_equity, utc_now
from api.trading_view.application.ports import InitialCapitalPort, PositionsPort, TradesPort
from api.trading_view.domain.views import OpenPositionsAggregate, OpenPositionView


class GetOpenPositionsInteractor:
    def __init__(
        self,
        positions: PositionsPort,
        trades: TradesPort,
        initial_capital: InitialCapitalPort,
    ) -> None:
        self._positions = positions
        self._trades = trades
        self._initial_capital = initial_capital

    async def execute(self, mode: str) -> OpenPositionsAggregate:
        items = await self._positions.list_open(mode)
        cap = self._initial_capital.for_mode(mode)
        if cap is None:
            equity: float | None = None
        else:
            realized = await self._trades.realized_pnl_until(mode, utc_now())
            equity = compute_equity(initial_capital=cap, realized_pnl_until=realized)
        return OpenPositionsAggregate(items=list(items), equity_usd=equity)


class GetPositionInteractor:
    def __init__(self, reader: PositionsPort) -> None:
        self._reader = reader

    async def execute(self, mode: str, position_id: str) -> OpenPositionView:
        view = await self._reader.get_by_id(mode, position_id)
        if view is None:
            raise EntityNotFoundError(f"position {position_id} not found")
        return view
