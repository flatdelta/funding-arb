"""Venue positions through the bot's gateways."""

from __future__ import annotations

from collections.abc import Mapping

from guardian.domain.exposure import VenueLeg, VenueRead
from guardian.infrastructure.bot_adapters import ExchangeGateway, ExchangePosition


def leg_from_position(position: ExchangePosition) -> VenueLeg:
    return VenueLeg(
        venue=position.exchange.name,
        symbol=position.symbol.value,
        qty=position.quantity.value,
        entry_price=position.entry_price.value,
        mark_price=None if position.mark_price is None else position.mark_price.value,
    )


class GatewayPositionSource:
    """``fetch_positions`` on every configured venue, one gateway each."""

    def __init__(self, gateways: Mapping[str, ExchangeGateway]) -> None:
        self._gateways = dict(gateways)

    async def read(self, venue: str) -> VenueRead:
        gateway = self._gateways.get(venue)
        if gateway is None:
            return VenueRead(venue=venue, ok=False, error="no gateway configured")
        positions = await gateway.fetch_positions()
        return VenueRead(venue=venue, legs=tuple(leg_from_position(p) for p in positions if not p.is_flat))
