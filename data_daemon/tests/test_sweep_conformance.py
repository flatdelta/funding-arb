"""Every sweep obeys the same lifecycle - asserted in one place."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest

from data_daemon.infrastructure.exchanges.apex_books import ApexBookSweep
from data_daemon.infrastructure.exchanges.backpack_book_ticker import BackpackBookTicker
from data_daemon.infrastructure.exchanges.backpack_books import BackpackBookSweep
from data_daemon.infrastructure.exchanges.book_stream import CACHE_MAX_AGE_SEC, SNAPSHOT_TTL_SEC
from data_daemon.infrastructure.exchanges.dydx_books import DydxBookStream
from data_daemon.infrastructure.exchanges.hyperliquid_books import HyperliquidBookStream
from data_daemon.infrastructure.exchanges.lighter_stats import LighterMarketStats
from data_daemon.infrastructure.exchanges.open_interest_sweep import OpenInterestSweep
from data_daemon.infrastructure.exchanges.pacifica_book import PacificaBookStream


_BOOK: Any = ([(100.0, 1.0)], [(101.0, 1.0)])


@dataclass
class _Rig:
    """One sweep under test: how to build it, feed it, and call it."""

    name: str
    build: Callable[[], Any]
    # Patch the object's network seam so each cycle pops one payload from
    # ``reads`` and appends to ``fetches``.
    wire: Callable[[Any, list[Any], list[int]], None]
    call: Callable[[Any], Awaitable[dict]]
    # One non-empty payload in this sweep's own shape.
    full: Any
    has_cached: bool = True
    # The sweep's effective snapshot TTL.
    ttl: float = SNAPSHOT_TTL_SEC


def _patch_read(obj: Any, attr: str, reads: list[Any], fetches: list[int]) -> None:
    async def fake(*args: Any, **kwargs: Any) -> Any:
        fetches.append(1)
        return reads.pop(0)

    setattr(obj, attr, fake)


def _patch_one(obj: Any, reads: list[Any], fetches: list[int]) -> None:
    """For per-symbol ``_one`` sweeps: the conformance calls ask for one symbol, so one ``_one`` call
    == one cycle.
    """

    async def fake_one(session: Any, symbol: Any) -> Any:
        fetches.append(1)
        payload = reads.pop(0)
        return payload.get(symbol) if isinstance(payload, dict) else payload

    obj._one = fake_one


_RIGS = [
    _Rig(
        name="apex",
        build=ApexBookSweep,
        wire=lambda o, r, f: _patch_one(o, r, f),
        call=lambda o: o.snapshot(["A"]),
        full={"A": _BOOK},
    ),
    _Rig(
        name="backpack_books",
        build=BackpackBookSweep,
        wire=lambda o, r, f: _patch_one(o, r, f),
        call=lambda o: o.snapshot(["A"]),
        full={"A": _BOOK},
    ),
    _Rig(
        name="backpack_ticker",
        build=BackpackBookTicker,
        wire=lambda o, r, f: _patch_read(o, "_read", r, f),
        call=lambda o: o.snapshot(["A"]),
        full={"A": (100.0, 101.0)},
        has_cached=False,
    ),
    _Rig(
        name="dydx",
        build=DydxBookStream,
        wire=lambda o, r, f: _patch_read(o, "_read", r, f),
        call=lambda o: o.snapshot(["A"]),
        full={"A": _BOOK},
    ),
    _Rig(
        name="hyperliquid",
        build=HyperliquidBookStream,
        wire=lambda o, r, f: _patch_read(o, "_read", r, f),
        call=lambda o: o.snapshot(["A"]),
        full={"A": _BOOK},
    ),
    _Rig(
        name="lighter_stats",
        build=LighterMarketStats,
        wire=lambda o, r, f: _patch_read(o, "_read", r, f),
        call=lambda o: o.snapshot(),
        full={"A": {"mark_price": "1"}},
        has_cached=False,
    ),
    _Rig(
        name="oi_sweep",
        build=lambda: OpenInterestSweep("fake", "https://fake/oi", unit="usd"),
        wire=lambda o, r, f: _patch_one(o, r, f),
        call=lambda o: o.snapshot(["A"]),
        full={"A": 123.0},
        ttl=4 * SNAPSHOT_TTL_SEC,
    ),
    _Rig(
        name="pacifica",
        build=PacificaBookStream,
        wire=lambda o, r, f: _patch_read(o, "_read", r, f),
        call=lambda o: o.snapshot(),
        full={"A": _BOOK},
        has_cached=False,
    ),
]

_IDS = [r.name for r in _RIGS]


def _rigged(rig: _Rig, reads: list[Any]) -> tuple[Any, list[int]]:
    obj = rig.build()
    fetches: list[int] = []
    rig.wire(obj, list(reads), fetches)
    return obj, fetches


class TestOneReadServesTheCycle:
    @pytest.mark.parametrize("rig", _RIGS, ids=_IDS)
    @pytest.mark.asyncio
    async def test_a_second_snapshot_within_ttl_spends_nothing(self, rig: _Rig) -> None:
        obj, fetches = _rigged(rig, [rig.full])

        first = await rig.call(obj)
        second = await rig.call(obj)

        assert first and first == second
        assert len(fetches) == 1


class TestAnEmptyReadIsNotCached:
    @pytest.mark.parametrize("rig", _RIGS, ids=_IDS)
    @pytest.mark.asyncio
    async def test_the_next_cycle_reads_again(self, rig: _Rig) -> None:
        """Caching nothing would blind the following cycle too."""
        obj, fetches = _rigged(rig, [{}, rig.full])

        assert await rig.call(obj) == {}
        assert await rig.call(obj)
        assert len(fetches) == 2


class TestTtlExpiryRereads:
    @pytest.mark.parametrize("rig", _RIGS, ids=_IDS)
    @pytest.mark.asyncio
    async def test_a_snapshot_within_its_ttl_is_served_and_past_it_re_read(self, rig: _Rig) -> None:
        obj, fetches = _rigged(rig, [rig.full, rig.full])

        await rig.call(obj)
        obj._read_at = asyncio.get_running_loop().time() - (rig.ttl + 1)
        await rig.call(obj)

        assert len(fetches) == 2


class TestAStaleCacheIsNotServedAsFresh:
    @pytest.mark.parametrize("rig", [r for r in _RIGS if r.has_cached], ids=[r.name for r in _RIGS if r.has_cached])
    @pytest.mark.asyncio
    async def test_cached_goes_empty_past_the_age_limit(self, rig: _Rig) -> None:
        obj, _ = _rigged(rig, [rig.full])

        await rig.call(obj)
        assert obj.cached()

        obj._read_at -= CACHE_MAX_AGE_SEC + 1

        assert obj.cached() == {}
