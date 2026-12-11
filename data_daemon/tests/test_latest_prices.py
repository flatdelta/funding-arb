"""The 60s latest-prices snapshot: handler, writer, scheduler, cex split."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from data_daemon.application.collect_latest_prices import CollectLatestPricesHandler
from data_daemon.application.tick_scheduler import TickScheduler
from data_daemon.domain.models import PriceRecord
from data_daemon.infrastructure.persistence.latest_prices_writer import JsonLatestPricesWriter
from shared.json_contracts import latest_prices_from_payload


NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


def _rec(sym: str, ex: str, price: float, price_time=None) -> PriceRecord:
    return PriceRecord(timestamp=NOW, symbol=sym, exchange=ex, price=price, price_time=price_time)


class _LightSource:
    """A CEX-style source: light fetch present, heavy fetch must not be used."""

    exchange_name = "bitget"

    def __init__(self, records):
        self._records = records
        self.light_calls = 0

    async def fetch_latest_prices(self, ts):
        self.light_calls += 1
        return self._records

    async def fetch_prices(self, ts):  # pragma: no cover - the handler must prefer the light path
        raise AssertionError("heavy fetch_prices must not run in the 60s loop")


class _HeavyOnlySource:
    """A DEX-style source: only the normal fetch exists."""

    exchange_name = "aster"

    def __init__(self, records):
        self._records = records

    async def fetch_prices(self, ts):
        return self._records


class _FailingSource:
    exchange_name = "kucoin"

    async def fetch_latest_prices(self, ts):
        raise TimeoutError("venue flaked")


class _CapturingWriter:
    def __init__(self):
        self.snapshots = []

    def write(self, snapshot):
        self.snapshots.append(snapshot)


class TestHandler:
    @pytest.mark.asyncio
    async def test_prefers_light_fetch_and_merges_sources(self):
        light = _LightSource([_rec("BTCUSDT", "bitget", 63000.0, NOW)])
        heavy = _HeavyOnlySource([_rec("BTCUSDT", "aster", 63010.0)])
        writer = _CapturingWriter()

        count = await CollectLatestPricesHandler([light, heavy], writer).execute()

        assert count == 2
        assert light.light_calls == 1
        (snap,) = writer.snapshots
        by_venue = {e.exchange: e for e in snap.prices}
        assert by_venue["bitget"].price == 63000.0
        assert by_venue["bitget"].price_time == NOW.isoformat()
        assert by_venue["aster"].price_time is None  # venue gave none - absent, not invented

    @pytest.mark.asyncio
    async def test_one_flaky_venue_does_not_cost_the_snapshot(self):
        writer = _CapturingWriter()

        count = await CollectLatestPricesHandler(
            [_FailingSource(), _HeavyOnlySource([_rec("ZBTUSDT", "aster", 0.086)])], writer
        ).execute()

        assert count == 1
        (snap,) = writer.snapshots
        assert [e.exchange for e in snap.prices] == ["aster"]


class TestWriter:
    def test_writes_a_parseable_snapshot_atomically(self, tmp_path):
        target = tmp_path / "market" / "latest_prices.json"
        writer = JsonLatestPricesWriter(target)
        capture = _CapturingWriter()

        # round-trip through the real handler so the payload is the contract's
        import asyncio

        asyncio.run(CollectLatestPricesHandler([_HeavyOnlySource([_rec("BTWUSDT", "bingx", 0.5)])], writer).execute())

        payload = json.loads(target.read_text())
        snap = latest_prices_from_payload(payload)
        assert snap is not None
        assert snap.prices[0].symbol == "BTWUSDT"
        assert not (tmp_path / "market" / "latest_prices.tmp").exists()
        _ = capture


class TestScheduler:
    def test_first_call_collects_then_waits_out_the_interval(self):
        s = TickScheduler()

        assert s.should_collect_latest_prices(60) is True
        s.mark_latest_prices_collected()
        assert s.should_collect_latest_prices(60) is False

    def test_elapsed_interval_reopens_the_gate(self):
        s = TickScheduler()
        s.mark_latest_prices_collected()
        s._last_latest_prices = datetime.now(UTC) - timedelta(seconds=61)

        assert s.should_collect_latest_prices(60) is True
