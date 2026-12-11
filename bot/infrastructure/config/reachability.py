"""Reachability pre-flight - the credential validator's network half."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from bot.application.ports.exchange_gateway import ExchangeGateway
    from bot.domain.value_objects.symbol import Exchange


DEFAULT_TIMEOUT_SEC = 30.0


@dataclass(frozen=True)
class VenueReachability:
    """One venue's answer. `error` is None exactly when `ok` is True."""

    venue: str
    ok: bool
    detail: str
    error: str | None = None


async def probe_venue(
    venue: Exchange,
    gateway: ExchangeGateway,
    *,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> VenueReachability:
    """Signed read-only probe of one venue. Never raises."""
    try:
        balance = await asyncio.wait_for(gateway.fetch_balance(), timeout=timeout_sec)
    except TimeoutError:
        return VenueReachability(
            venue=venue.name,
            ok=False,
            detail="",
            error=f"timeout after {timeout_sec:g}s",
        )
    except Exception as exc:  # a pre-flight reports failures, it does not propagate them
        return VenueReachability(
            venue=venue.name,
            ok=False,
            detail="",
            error=f"{type(exc).__name__}: {_one_line(str(exc))}",
        )
    return VenueReachability(
        venue=venue.name,
        ok=True,
        detail=f"equity={balance.total_equity.amount:.2f} free={balance.free_margin.amount:.2f}",
    )


async def check_reachability(
    gateways: Mapping[Exchange, ExchangeGateway],
    *,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> list[VenueReachability]:
    """Probe every configured venue concurrently, in registry order."""
    venues = list(gateways)
    results = await asyncio.gather(*(probe_venue(venue, gateways[venue], timeout_sec=timeout_sec) for venue in venues))
    return list(results)


def _one_line(message: str, *, limit: int = 200) -> str:
    """Collapse a gateway error to one printable line."""
    collapsed = " ".join(message.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1] + "…"
