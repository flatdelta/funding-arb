"""Tests for EdgexSource - edgeX's public quote WebSocket, v2 universe."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import aiohttp
import pytest

from data_daemon.infrastructure.exchanges.edgex_source import (
    EdgexSource,
    _interval_hours,
    _norm_symbol,
    _to_float,
)


_TS = datetime(2026, 8, 1, tzinfo=UTC)

# 4h apart, as every v2 contract settles today.
_FUNDING_TIME = 1785614400000
_NEXT_FUNDING_TIME = 1785628800000


def _ticker(
    contract_id: str = "30000081",
    name: str = "LABUSDC",
    *,
    bid: str = "0.1350",
    ask: str = "0.1355",
    mark: str = "0.1352",
    rate: str = "0.00005",
    oi: str = "119085.00",
    market_open: bool = True,
) -> dict:
    return {
        "contractId": contract_id,
        "contractName": name,
        "markPrice": mark,
        "indexPrice": mark,
        "openInterest": oi,
        "fundingRate": rate,
        "fundingTime": str(_FUNDING_TIME),
        "nextFundingTime": str(_NEXT_FUNDING_TIME),
        "bestBidPrice": bid,
        "bestAskPrice": ask,
        "marketOpen": market_open,
    }


class _FakeMsg:
    type = aiohttp.WSMsgType.TEXT

    def __init__(self, payload: dict) -> None:
        self.data = json.dumps(payload)


class _FakeWs:
    """Replays a snapshot per subscribed channel; records what was asked."""

    def __init__(self, frames: dict[str, list[dict]]) -> None:
        self._frames = frames
        self.subscribed: list[str] = []
        self.pongs = 0
        self._queue: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        if payload.get("type") == "subscribe":
            channel = payload["channel"]
            self.subscribed.append(channel)
            self._queue.append(
                {
                    "type": "quote-event",
                    "channel": channel,
                    "content": {"dataType": "Snapshot", "data": self._frames.get(channel, [])},
                }
            )
        elif payload.get("type") == "pong":
            self.pongs += 1

    async def receive(self) -> _FakeMsg:
        if self._queue:
            return _FakeMsg(self._queue.pop(0))
        return _FakeMsg({"type": "ping", "time": "1"})

    async def __aenter__(self) -> _FakeWs:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, frames: dict[str, list[dict]]) -> None:
        self.frames = frames
        self.connections = 0
        self.ws = _FakeWs(frames)
        self.closed = False

    def ws_connect(self, url: str, **kw: Any) -> _FakeWs:
        self.connections += 1
        self.ws = _FakeWs(self.frames)
        return self.ws

    async def close(self) -> None:
        self.closed = True


def _source(frames: dict[str, list[dict]]) -> tuple[EdgexSource, _FakeSession]:
    src = EdgexSource()
    session = _FakeSession(frames)
    src._session = session  # type: ignore[assignment]
    return src, session


# the universe


@pytest.mark.asyncio
async def test_collects_the_universe_the_bot_trades() -> None:
    # LAB exists only on v2 and had no row at all while this read v1.
    src, _ = _source({"ticker.all.1s": [_ticker(), _ticker("30000001", "BTCUSDC")]})

    records = await src.fetch_funding_rates(_TS)

    assert {r.symbol for r in records} == {"LABUSDT", "BTCUSDT"}


@pytest.mark.asyncio
async def test_it_subscribes_to_the_bulk_ticker_channel() -> None:
    src, session = _source({"ticker.all.1s": [_ticker()]})

    await src.fetch_funding_rates(_TS)

    assert session.ws.subscribed == ["ticker.all.1s"]


def test_usdc_contracts_normalise_to_the_canonical_suffix() -> None:
    # Every other venue in the dataset quotes USDT, and pairing is by name.
    assert _norm_symbol("BTCUSDC") == "BTCUSDT"
    assert _norm_symbol("BTCUSD") == "BTCUSDT"
    assert _norm_symbol("BTCUSDT") == "BTCUSDT"


# funding


@pytest.mark.asyncio
async def test_funding_is_annualised_by_the_contracts_own_cadence() -> None:
    src, _ = _source({"ticker.all.1s": [_ticker(rate="0.00005")]})

    (record,) = await src.fetch_funding_rates(_TS)

    assert record.rate == 5e-05
    assert record.interval_hours == 4
    assert record.rate_8h == pytest.approx(0.0001)


def test_the_cadence_comes_from_the_two_settlement_stamps() -> None:
    # v1 published fundingRateIntervalMin; v2 publishes the schedule instead,
    # and the gap between the stamps is the same fact.
    assert _interval_hours({"fundingTime": "0", "nextFundingTime": str(8 * 3_600_000)}) == 8
    assert _interval_hours({"fundingTime": "0", "nextFundingTime": str(3_600_000)}) == 1


def test_an_unusable_schedule_falls_back_to_four_hours() -> None:
    assert _interval_hours({}) == 4
    assert _interval_hours({"fundingTime": "100", "nextFundingTime": "100"}) == 4


@pytest.mark.asyncio
async def test_a_contract_without_a_rate_is_skipped() -> None:
    row = _ticker()
    del row["fundingRate"]
    src, _ = _source({"ticker.all.1s": [row]})

    assert await src.fetch_funding_rates(_TS) == []


# prices


@pytest.mark.asyncio
async def test_prices_come_from_the_mark() -> None:
    src, _ = _source({"ticker.all.1s": [_ticker(mark="0.1352")]})

    (record,) = await src.fetch_prices(_TS)

    assert record.symbol == "LABUSDT"
    assert record.price == pytest.approx(0.1352)


@pytest.mark.asyncio
async def test_a_missing_mark_falls_back_to_the_index() -> None:
    row = _ticker()
    row["markPrice"] = "0"
    row["indexPrice"] = "0.1349"
    src, _ = _source({"ticker.all.1s": [row]})

    (record,) = await src.fetch_prices(_TS)

    assert record.price == pytest.approx(0.1349)


# liquidity


@pytest.mark.asyncio
async def test_liquidity_is_published_in_bulk_at_last() -> None:
    src, _ = _source({"ticker.all.1s": [_ticker()]})

    (record,) = await src.fetch_liquidity(_TS)

    assert record.symbol == "LABUSDT"
    assert record.best_bid == pytest.approx(0.1350)
    assert record.best_ask == pytest.approx(0.1355)
    assert record.bid_ask_pct == pytest.approx((0.1355 - 0.1350) / 0.13525 * 100)


@pytest.mark.asyncio
async def test_open_interest_is_converted_to_usd() -> None:
    src, _ = _source({"ticker.all.1s": [_ticker(oi="1000", mark="0.5")]})

    (record,) = await src.fetch_liquidity(_TS)

    assert record.oi_usd == pytest.approx(500.0)


@pytest.mark.asyncio
async def test_a_one_sided_book_yields_no_quote() -> None:
    # Extended taught us this: a venue echoing its mark into both sides reports
    # a zero spread, and zero spread reads as flawless liquidity, so the
    # thinnest markets would look like the best ones.
    src, _ = _source({"ticker.all.1s": [_ticker(bid="0.1352", ask="0.1352")]})

    assert await src.fetch_liquidity(_TS) == []


@pytest.mark.asyncio
async def test_a_crossed_book_yields_no_quote() -> None:
    src, _ = _source({"ticker.all.1s": [_ticker(bid="0.14", ask="0.13")]})

    assert await src.fetch_liquidity(_TS) == []


@pytest.mark.asyncio
async def test_a_closed_market_is_skipped_everywhere() -> None:
    # Its book is stale by definition.
    src, _ = _source({"ticker.all.1s": [_ticker(market_open=False)]})

    assert await src.fetch_funding_rates(_TS) == []
    assert await src.fetch_liquidity(_TS) == []


# depth


@pytest.mark.asyncio
async def test_depth_sums_the_notional_inside_the_band() -> None:
    frames = {
        "ticker.all.1s": [_ticker()],
        "depth.30000081.15": [
            {
                "contractId": 30000081,
                "bids": [["0.1350", "1000"], ["0.1340", "2000"], ["0.1000", "9999"]],
                "asks": [["0.1355", "1000"], ["0.1365", "2000"], ["0.2000", "9999"]],
            }
        ],
    }
    src, _ = _source(frames)

    record = await src.fetch_orderbook_depth("LABUSDT", _TS, depth_range_pct=5.0)

    # The far levels sit outside +/-5% of mid and must not be counted.
    expected = 0.1350 * 1000 + 0.1340 * 2000 + 0.1355 * 1000 + 0.1365 * 2000
    assert record is not None
    assert record.depth_usd == pytest.approx(expected)


@pytest.mark.asyncio
async def test_depth_for_an_unknown_symbol_is_none() -> None:
    src, _ = _source({"ticker.all.1s": [_ticker()]})

    assert await src.fetch_orderbook_depth("NOPEUSDT", _TS) is None


@pytest.mark.asyncio
async def test_depth_for_an_empty_book_is_measured_at_zero() -> None:
    """The venue answered; the book holds nothing."""
    frames = {
        "ticker.all.1s": [_ticker()],
        "depth.30000081.15": [{"contractId": 30000081, "bids": [], "asks": []}],
    }
    src, _ = _source(frames)

    rec = await src.fetch_orderbook_depth("LABUSDT", _TS)

    assert rec is not None
    assert (rec.depth_usd, rec.depth_basis, rec.bid_ask_pct) == (0.0, "book", 0.0)


# transport


@pytest.mark.asyncio
async def test_one_cycle_opens_one_socket() -> None:
    # Funding, prices and liquidity are three calls wanting one snapshot.
    src, session = _source({"ticker.all.1s": [_ticker()]})

    await src.fetch_funding_rates(_TS)
    await src.fetch_prices(_TS)
    await src.fetch_liquidity(_TS)

    assert session.connections == 1


@pytest.mark.asyncio
async def test_the_server_heartbeat_is_answered() -> None:
    src, session = _source({"ticker.all.1s": [_ticker()]})

    class _PingFirst(_FakeWs):
        def __init__(self, frames: dict[str, list[dict]]) -> None:
            super().__init__(frames)
            self._pinged = False

        async def receive(self) -> _FakeMsg:
            if not self._pinged:
                self._pinged = True
                return _FakeMsg({"type": "ping", "time": "1693208170000"})
            return await super().receive()

    made: list[_PingFirst] = []

    def _connect(url: str, **kw: Any) -> _PingFirst:
        ws = _PingFirst(session.frames)
        made.append(ws)
        return ws

    session.ws_connect = _connect  # type: ignore[assignment]

    await src.fetch_funding_rates(_TS)

    assert made[0].pongs == 1


@pytest.mark.asyncio
async def test_a_channel_error_is_raised_not_swallowed() -> None:
    src, session = _source({})

    class _Erroring(_FakeWs):
        async def receive(self) -> _FakeMsg:
            return _FakeMsg({"type": "error", "channel": "ticker.all.1s", "msg": "nope"})

    session.ws_connect = lambda url, **kw: _Erroring({})  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="edgex ws error"):
        await src.fetch_funding_rates(_TS)


def test_to_float_tolerates_the_venues_junk() -> None:
    assert _to_float("1.5") == 1.5
    assert _to_float(None) is None
    assert _to_float("abc") is None


@pytest.mark.asyncio
async def test_close_releases_the_session() -> None:
    src, session = _source({"ticker.all.1s": [_ticker()]})

    await src.close()

    assert session.closed is True


# edges the venue actually produces


def test_a_contract_with_no_recognised_quote_suffix_still_normalises() -> None:
    assert _norm_symbol("WEIRD") == "WEIRDUSDT"


def test_depth_levels_are_read_in_either_shape() -> None:
    # v2 sends [price, size]; v1 sent {price, size}.
    from data_daemon.infrastructure.exchanges.edgex_source import _level_price, _level_size

    assert _level_price(["1.5", "10"]) == "1.5"
    assert _level_size(["1.5", "10"]) == "10"
    assert _level_price({"price": "1.5", "size": "10"}) == "1.5"
    assert _level_size({"price": "1.5", "size": "10"}) == "10"
    assert _level_price([]) is None
    assert _level_size(["1.5"]) is None


def test_a_level_missing_its_numbers_is_ignored_not_counted_as_zero() -> None:
    from data_daemon.infrastructure.exchanges.edgex_source import _parse_levels

    levels = [["10", "1"], ["bad", "1"], ["9", None], ["8", "2"]]

    assert _parse_levels(levels) == [(10.0, 1.0), (8.0, 2.0)]


@pytest.mark.asyncio
async def test_a_second_cycle_reconnects_once_the_snapshot_is_stale() -> None:
    import data_daemon.infrastructure.exchanges.edgex_source as mod

    src, session = _source({"ticker.all.1s": [_ticker()]})
    await src.fetch_funding_rates(_TS)
    src._snapshot_at -= mod._SNAPSHOT_TTL_SEC + 1

    await src.fetch_funding_rates(_TS)

    assert session.connections == 2


@pytest.mark.asyncio
async def test_depth_resolves_the_contract_id_without_a_prior_call() -> None:
    frames = {
        "ticker.all.1s": [_ticker()],
        "depth.30000081.15": [{"contractId": 30000081, "bids": [["0.1", "1"]], "asks": [["0.2", "1"]]}],
    }
    src, session = _source(frames)

    record = await src.fetch_orderbook_depth("LABUSDT", _TS)

    assert record is not None
    assert session.connections == 2  # tickers to learn the id, then depth


@pytest.mark.asyncio
async def test_a_depth_socket_failure_is_raised_so_the_counter_sees_it() -> None:
    src, session = _source({"ticker.all.1s": [_ticker()]})
    await src.fetch_funding_rates(_TS)

    def _boom(url: str, **kw: Any) -> _FakeWs:
        raise RuntimeError("socket refused")

    session.ws_connect = _boom  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="socket refused"):
        await src.fetch_orderbook_depth("LABUSDT", _TS)


@pytest.mark.asyncio
async def test_a_closed_socket_ends_the_wait_instead_of_hanging() -> None:
    src, session = _source({})

    class _Closing(_FakeWs):
        async def receive(self) -> object:
            class _Closed:
                type = aiohttp.WSMsgType.CLOSED

            return _Closed()

    session.ws_connect = lambda url, **kw: _Closing({})  # type: ignore[assignment]

    assert await src.fetch_funding_rates(_TS) == []


@pytest.mark.asyncio
async def test_connect_opens_a_session_and_close_is_safe_without_one() -> None:
    src = EdgexSource()
    await src.connect()
    try:
        assert src._session is not None
    finally:
        await src.close()

    assert await EdgexSource().close() is None


@pytest.mark.asyncio
async def test_a_contract_priced_at_zero_yields_no_price_row() -> None:
    row = _ticker()
    row["markPrice"] = "0"
    row["indexPrice"] = "0"
    src, _ = _source({"ticker.all.1s": [row]})

    assert await src.fetch_prices(_TS) == []


@pytest.mark.asyncio
async def test_a_cadence_shorter_than_an_hour_falls_back() -> None:
    # round() would give 0, and dividing by it would be worse than the default.
    row = _ticker()
    row["nextFundingTime"] = str(_FUNDING_TIME + 60_000)
    src, _ = _source({"ticker.all.1s": [row]})

    (record,) = await src.fetch_funding_rates(_TS)

    assert record.interval_hours == 4


def test_it_reports_itself_under_the_dataset_name() -> None:
    # Records are keyed by this string across the whole dataset.
    assert EdgexSource().exchange_name == "edgex"


class TestBulkDepthDegrades:
    """The book socket is separate from the ticker one, so a failure there costs depth and nothing else
    - this venue is going live and its quotes and open interest must survive it.
    """

    @pytest.mark.asyncio
    async def test_a_failed_book_read_leaves_quotes_and_oi_standing(self) -> None:
        src, _session = _source({"ticker.all.1s": [_ticker()]})

        class _Books:
            @staticmethod
            async def snapshot(ids: list[str]) -> dict:
                raise RuntimeError("socket down")

        src._books = _Books()  # type: ignore[assignment]

        records = await src.fetch_liquidity(_TS)

        assert len(records) == 1
        assert records[0].best_bid > 0
        assert records[0].oi_usd > 0
        assert records[0].depth_usd == 0.0
