"""Tests for CoinwSource - REST for most of it, the socket for funding."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import aiohttp
import pytest

from data_daemon.infrastructure.exchanges.coinw_source import (
    CoinwSource,
    _norm_symbol,
    _parse_levels,
    _to_float,
)


_TS = datetime(2026, 8, 1, tzinfo=UTC)

_INSTRUMENTS = {
    "code": 0,
    "data": [
        {"name": "BTC", "base": "btc", "quote": "usdt", "status": "online", "settledPeriod": 8},
        {"name": "SOL", "base": "sol", "quote": "usdt", "status": "online", "settledPeriod": 4},
        {"name": "DEAD", "base": "dead", "quote": "usdt", "status": "offline", "settledPeriod": 8},
    ],
}

_TICKERS = {
    "code": 0,
    "data": [
        {"name": "BTC", "quote_coin": "usdt", "fair_price": 62815.2, "last_price": 62800.0},
        {"name": "SOL", "quote_coin": "usdt", "fair_price": 0.0, "last_price": 145.5},
        {"name": "DEAD", "quote_coin": "usdt", "fair_price": 1.0, "last_price": 1.0},
    ],
}

_DEPTH = {
    "code": 0,
    "data": {
        "bids": [{"p": 62800.0, "m": 2.0}, {"p": 62000.0, "m": 5.0}, {"p": 10.0, "m": 999.0}],
        "asks": [{"p": 62810.0, "m": 3.0}, {"p": 63000.0, "m": 4.0}, {"p": 99999.0, "m": 999.0}],
        "t": 1785600000000,
    },
}


class _FakeResp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def __aenter__(self) -> _FakeResp:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def json(self, content_type: object = None) -> Any:
        return self._payload


class _FakeMsg:
    type = aiohttp.WSMsgType.TEXT

    def __init__(self, payload: dict) -> None:
        self.data = json.dumps(payload)


class _FakeWs:
    """Acks each subscribe, then pushes one funding frame per pair."""

    def __init__(self, rates: dict[str, dict]) -> None:
        self._rates = rates
        self.subscribed: list[str] = []
        self._queue: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        pair = (payload.get("params") or {}).get("pairCode")
        if pair:
            self.subscribed.append(pair)
            self._queue.append({"channel": "subscribe", "pairCode": pair})
            if pair.lower() in self._rates:
                self._queue.append({"pairCode": pair, "data": self._rates[pair.lower()]})

    async def receive(self) -> _FakeMsg:
        if self._queue:
            return _FakeMsg(self._queue.pop(0))
        raise TimeoutError

    async def __aenter__(self) -> _FakeWs:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, routes: dict[str, Any], rates: dict[str, dict] | None = None) -> None:
        self._routes = routes
        self.urls: list[str] = []
        self.ws = _FakeWs(rates or {})
        self.closed = False

    def get(self, url: str) -> _FakeResp:
        self.urls.append(url)
        for needle, payload in self._routes.items():
            if needle in url:
                return _FakeResp(payload)
        raise AssertionError(f"unexpected URL: {url}")  # pragma: no cover - test guard

    def ws_connect(self, url: str, **kw: Any) -> _FakeWs:
        return self.ws

    async def close(self) -> None:
        self.closed = True


def _source(rates: dict[str, dict] | None = None) -> tuple[CoinwSource, _FakeSession]:
    src = CoinwSource()
    session = _FakeSession({"instruments": _INSTRUMENTS, "tickers": _TICKERS, "depth": _DEPTH}, rates)
    src._session = session  # type: ignore[assignment]
    return src, session


# funding: the socket, and only the socket


@pytest.mark.asyncio
async def test_funding_comes_from_the_socket_signs_and_all() -> None:
    src, _ = _source(
        {
            "btc": {"r": 4.502e-05, "h": 8, "n": "btc"},
            "sol": {"r": -8.312e-05, "h": 4, "n": "sol"},
        }
    )

    records = {r.symbol: r for r in await src.fetch_funding_rates(_TS)}

    assert records["BTCUSDT"].rate == pytest.approx(4.502e-05)
    # Negative rates must survive: REST reported this one positive.
    assert records["SOLUSDT"].rate == pytest.approx(-8.312e-05)


@pytest.mark.asyncio
async def test_no_rest_call_is_made_for_funding() -> None:
    # /v1/perpum/fundingRate answers, and its answer is last-settled.
    src, session = _source({"btc": {"r": 1e-05, "h": 8, "n": "btc"}})

    await src.fetch_funding_rates(_TS)

    assert not any("fundingRate" in url for url in session.urls)


@pytest.mark.asyncio
async def test_the_cadence_comes_from_the_frame_not_a_constant() -> None:
    # 8h on 198 contracts, 4h on 133, 1h on one - a fixed interval would be
    # wrong for a third of the venue.
    src, _ = _source({"sol": {"r": 1e-04, "h": 4, "n": "sol"}})

    (record,) = [r for r in await src.fetch_funding_rates(_TS) if r.symbol == "SOLUSDT"]

    assert record.interval_hours == 4
    assert record.rate_8h == pytest.approx(1e-04 * 2)


@pytest.mark.asyncio
async def test_a_frame_without_a_cadence_falls_back_to_the_instrument() -> None:
    src, _ = _source({"sol": {"r": 1e-04, "n": "sol"}})

    (record,) = [r for r in await src.fetch_funding_rates(_TS) if r.symbol == "SOLUSDT"]

    assert record.interval_hours == 4  # settledPeriod from /instruments


@pytest.mark.asyncio
async def test_it_subscribes_once_per_online_contract() -> None:
    src, session = _source({"btc": {"r": 1e-05, "h": 8, "n": "btc"}})

    await src.fetch_funding_rates(_TS)

    # No all-symbols channel exists, and the offline contract is skipped.
    assert sorted(session.ws.subscribed) == ["BTC", "SOL"]


@pytest.mark.asyncio
async def test_a_contract_that_never_reports_costs_only_itself() -> None:
    # The socket goes quiet once it has worked through what it has.
    src, _ = _source({"btc": {"r": 1e-05, "h": 8, "n": "btc"}})

    records = await src.fetch_funding_rates(_TS)

    assert {r.symbol for r in records} == {"BTCUSDT"}


# instruments and prices


@pytest.mark.asyncio
async def test_offline_contracts_are_not_collected() -> None:
    src, _ = _source()

    prices = await src.fetch_prices(_TS)

    assert "DEADUSDT" not in {p.symbol for p in prices}


@pytest.mark.asyncio
async def test_prices_prefer_the_fair_price_and_fall_back_to_last() -> None:
    src, _ = _source()

    prices = {p.symbol: p.price for p in await src.fetch_prices(_TS)}

    assert prices["BTCUSDT"] == pytest.approx(62815.2)
    assert prices["SOLUSDT"] == pytest.approx(145.5)


def test_symbols_take_the_canonical_form() -> None:
    assert _norm_symbol("BTC", "usdt") == "BTCUSDT"
    assert _norm_symbol("BTCUSDT", "usdt") == "BTCUSDT"


# liquidity


@pytest.mark.asyncio
async def test_bulk_liquidity_is_empty_rather_than_zero_spread() -> None:
    # The venue publishes no book and no open interest in bulk.
    src, _ = _source()

    assert await src.fetch_liquidity(_TS) == []


@pytest.mark.asyncio
async def test_depth_sums_the_notional_inside_the_band() -> None:
    src, _ = _source()

    record = await src.fetch_orderbook_depth("BTCUSDT", _TS, depth_range_pct=5.0)

    assert record is not None
    expected = 62800.0 * 2.0 + 62000.0 * 5.0 + 62810.0 * 3.0 + 63000.0 * 4.0
    assert record.depth_usd == pytest.approx(expected)
    assert record.best_bid == pytest.approx(62800.0)


@pytest.mark.asyncio
async def test_depth_asks_the_venue_for_the_base_it_understands() -> None:
    src, session = _source()

    await src.fetch_orderbook_depth("BTCUSDT", _TS)

    assert any("depth?base=btc" in url for url in session.urls)


@pytest.mark.asyncio
async def test_depth_for_an_unknown_symbol_is_none() -> None:
    src, _ = _source()

    assert await src.fetch_orderbook_depth("NOPEUSDT", _TS) is None


def test_a_level_missing_its_numbers_is_skipped_not_counted_as_zero() -> None:
    levels = [{"p": 10.0, "m": 1.0}, {"p": None, "m": 1.0}, {"p": 9.0, "m": None}, {"p": 8.0, "m": 2.0}]

    assert _parse_levels(levels) == [(10.0, 1.0), (8.0, 2.0)]


def test_to_float_tolerates_the_venues_junk() -> None:
    assert _to_float("1.5") == 1.5
    assert _to_float(None) is None
    assert _to_float("abc") is None


@pytest.mark.asyncio
async def test_close_releases_the_session() -> None:
    src, session = _source()

    await src.close()

    assert session.closed is True


def test_it_reports_itself_under_the_dataset_name() -> None:
    assert CoinwSource().exchange_name == "coinw"


# edges the venue actually produces


@pytest.mark.asyncio
async def test_an_empty_instrument_list_yields_nothing_rather_than_a_socket() -> None:
    src = CoinwSource()
    src._session = _FakeSession({"instruments": {"code": 0, "data": []}})  # type: ignore[assignment]

    assert await src.fetch_funding_rates(_TS) == []


@pytest.mark.asyncio
async def test_a_contract_missing_its_name_or_base_is_skipped() -> None:
    src = CoinwSource()
    src._session = _FakeSession(  # type: ignore[assignment]
        {
            "instruments": {
                "code": 0,
                "data": [
                    {"name": "BTC", "status": "online"},
                    {"base": "eth", "status": "online"},
                    {"name": "SOL", "base": "sol", "status": "online", "settledPeriod": 4},
                ],
            }
        }
    )

    contracts = await src._ensure_contracts()

    assert set(contracts) == {"SOLUSDT"}


@pytest.mark.asyncio
async def test_a_zero_settlement_period_falls_back_to_eight_hours() -> None:
    src = CoinwSource()
    src._session = _FakeSession(  # type: ignore[assignment]
        {"instruments": {"code": 0, "data": [{"name": "X", "base": "x", "status": "online", "settledPeriod": 0}]}}
    )

    await src._ensure_contracts()

    assert src._intervals["XUSDT"] == 8


@pytest.mark.asyncio
async def test_contracts_are_fetched_once_and_reused() -> None:
    src, session = _source({"btc": {"r": 1e-05, "h": 8, "n": "btc"}})

    await src.fetch_funding_rates(_TS)
    await src.fetch_prices(_TS)

    assert sum(1 for u in session.urls if "instruments" in u) == 1


@pytest.mark.asyncio
async def test_a_frame_for_an_unknown_pair_is_ignored() -> None:
    # The socket is shared across the venue; a pair we do not track must not
    # invent a symbol.
    src, _ = _source({"btc": {"r": 1e-05, "h": 8, "n": "btc"}, "ghost": {"r": 1.0, "h": 8}})

    records = await src.fetch_funding_rates(_TS)

    assert {r.symbol for r in records} == {"BTCUSDT"}


@pytest.mark.asyncio
async def test_a_frame_without_a_rate_is_ignored() -> None:
    src, session = _source()
    session.ws._queue.append({"pairCode": "BTC", "data": {"h": 8}})

    assert await src.fetch_funding_rates(_TS) == []


@pytest.mark.asyncio
async def test_prices_skip_a_row_the_instrument_list_does_not_know() -> None:
    src, _ = _source()

    prices = await src.fetch_prices(_TS)

    assert "DEADUSDT" not in {p.symbol for p in prices}


@pytest.mark.asyncio
async def test_a_book_with_one_side_empty_is_measured_at_zero_depth() -> None:
    """A venue that ANSWERED with a bare side is measured - depth 0, basis stamped - so the gate
    refuses it on depth instead of skipping the check as unmeasured.
    """
    src = CoinwSource()
    src._session = _FakeSession(  # type: ignore[assignment]
        {
            "instruments": _INSTRUMENTS,
            "depth": {"code": 0, "data": {"bids": [{"p": 1.0, "m": 1.0}], "asks": []}},
        }
    )

    rec = await src.fetch_orderbook_depth("BTCUSDT", _TS)

    assert rec is not None
    assert (rec.depth_usd, rec.depth_basis) == (0.0, "book")
    assert rec.bid_ask_pct == 0.0  # no spread exists - spread stays unmeasured
    assert (rec.best_bid, rec.best_ask) == (1.0, 0.0)


@pytest.mark.asyncio
async def test_a_crossed_book_is_measured_with_no_trusted_touch() -> None:
    """Crossed = the venue answered garbage: neither touch is usable, so both zero out (the writer maps
    0 to null) - but the venue did answer, so the row is measured at depth 0 rather than filed as a
    gap.
    """
    src = CoinwSource()
    src._session = _FakeSession(  # type: ignore[assignment]
        {
            "instruments": _INSTRUMENTS,
            "depth": {"code": 0, "data": {"bids": [{"p": 2.0, "m": 1.0}], "asks": [{"p": 1.0, "m": 1.0}]}},
        }
    )

    rec = await src.fetch_orderbook_depth("BTCUSDT", _TS)

    assert rec is not None
    assert (rec.depth_usd, rec.depth_basis) == (0.0, "book")
    assert (rec.best_bid, rec.best_ask) == (0.0, 0.0)


def test_a_non_dict_depth_level_is_skipped() -> None:
    assert _parse_levels([{"p": 10.0, "m": 1.0}, "junk", {"p": 9.0, "m": 1.0}]) == [(10.0, 1.0), (9.0, 1.0)]


@pytest.mark.asyncio
async def test_connect_opens_a_session_and_close_releases_it() -> None:
    src = CoinwSource()
    await src.connect()
    try:
        assert src._session is not None
    finally:
        await src.close()

    assert await CoinwSource().close() is None


@pytest.mark.asyncio
async def test_a_non_text_frame_ends_the_collection() -> None:
    class _Binary:
        type = aiohttp.WSMsgType.BINARY
        data = b""

    src, session = _source({"btc": {"r": 1e-05, "h": 8, "n": "btc"}})

    async def _receive():
        return _Binary()

    session.ws.receive = _receive  # type: ignore[method-assign]

    assert await src.fetch_funding_rates(_TS) == []


@pytest.mark.asyncio
async def test_a_price_row_that_is_not_a_dict_is_skipped() -> None:
    src = CoinwSource()
    src._session = _FakeSession(  # type: ignore[assignment]
        {"instruments": _INSTRUMENTS, "tickers": {"code": 0, "data": ["junk", _TICKERS["data"][0]]}}
    )

    prices = await src.fetch_prices(_TS)

    assert [p.symbol for p in prices] == ["BTCUSDT"]


@pytest.mark.asyncio
async def test_a_symbol_priced_at_zero_yields_no_row() -> None:
    src = CoinwSource()
    src._session = _FakeSession(  # type: ignore[assignment]
        {
            "instruments": _INSTRUMENTS,
            "tickers": {"code": 0, "data": [{"name": "BTC", "quote_coin": "usdt", "fair_price": 0, "last_price": 0}]},
        }
    )

    assert await src.fetch_prices(_TS) == []


@pytest.mark.asyncio
async def test_a_repeated_frame_for_the_same_pair_is_ignored() -> None:
    # The channel pushes continuously; the first reading per contract is taken
    # and later ones must not overwrite or double-count it.
    src, session = _source({"btc": {"r": 1e-05, "h": 8, "n": "btc"}})
    original_send = session.ws.send_json

    async def _send_then_repeat(payload: dict) -> None:
        await original_send(payload)
        if (payload.get("params") or {}).get("pairCode") == "BTC":
            session.ws._queue.append({"pairCode": "BTC", "data": {"r": 9.9, "h": 8, "n": "btc"}})

    session.ws.send_json = _send_then_repeat  # type: ignore[method-assign]

    records = [r for r in await src.fetch_funding_rates(_TS) if r.symbol == "BTCUSDT"]

    assert len(records) == 1
    assert records[0].rate == pytest.approx(1e-05)
