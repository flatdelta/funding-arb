"""Tests for the apex order-book sweep."""

from __future__ import annotations

from typing import Any

import pytest

from data_daemon.infrastructure.exchanges import apex_books
from data_daemon.infrastructure.exchanges.apex_books import ApexBookSweep, is_prediction_market


def _book(bids: list | None = None, asks: list | None = None) -> tuple:
    return (
        [(100.0, 2.0)] if bids is None else bids,
        [(101.0, 1.0)] if asks is None else asks,
    )


class TestPredictionMarkets:
    @pytest.mark.parametrize(
        "symbol",
        [
            "76ers_Win_Against_Hawks_Dec14USDT",
            "ARS_Win_Against_MUN_Jan25_EPLUSDT",
            "2_cuts_25bps_Fed_rate_2025USDT",
            "Opensea_FDV_above_1B_24h_After_LaunchUSDT",  # pragma: allowlist secret
        ],
    )
    def test_event_contracts_are_recognised(self, symbol: str) -> None:
        assert is_prediction_market(symbol)

    @pytest.mark.parametrize("symbol", ["BTCUSDT", "1000BONKUSDT", "1000000MOGUSDT", "AAPLUSDT", "0GUSDT"])
    def test_real_perps_are_kept(self, symbol: str) -> None:
        """Including the stock perps - those pair elsewhere and the tradfi blacklist is what handles
        them.
        """
        assert not is_prediction_market(symbol)


class TestQuotes:
    def test_two_sided_book_quotes(self) -> None:
        assert ApexBookSweep.bid_ask(_book()) == (100.0, 101.0)

    def test_the_touch_is_taken_by_value_not_by_position(self) -> None:
        """This venue returns bids descending over REST and ascending over its socket."""
        ascending = ([(98.0, 1.0), (99.0, 1.0), (100.0, 2.0)], [(101.0, 1.0), (102.0, 1.0)])
        descending = ([(100.0, 2.0), (99.0, 1.0), (98.0, 1.0)], [(101.0, 1.0), (102.0, 1.0)])

        assert ApexBookSweep.bid_ask(ascending) == ApexBookSweep.bid_ask(descending) == (100.0, 101.0)

    @pytest.mark.parametrize(
        "book",
        [([], [(101.0, 1.0)]), ([(100.0, 2.0)], []), ([(102.0, 2.0)], [(101.0, 1.0)])],
        ids=["no-bid", "no-ask", "crossed"],
    )
    def test_a_book_that_is_not_two_sided_quotes_nothing(self, book: tuple) -> None:
        assert ApexBookSweep.bid_ask(book) == (0.0, 0.0)


class TestDepth:
    def test_sums_both_sides_in_usd(self) -> None:
        book = ([(99.0, 2.0), (98.0, 3.0)], [(101.0, 1.0), (102.0, 4.0)])

        assert ApexBookSweep.depth_usd(book, 5.0) == pytest.approx(1001.0)

    def test_only_levels_inside_the_band_count(self) -> None:
        book = ([(100.0, 1.0), (50.0, 100.0)], [(102.0, 1.0), (200.0, 100.0)])

        assert ApexBookSweep.depth_usd(book, 1.0) == pytest.approx(202.0)

    def test_a_one_sided_book_has_no_measurable_depth(self) -> None:
        assert ApexBookSweep.depth_usd(([], [(101.0, 1.0)]), 1.0) == 0.0


# transport


class _FakeResp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def __aenter__(self) -> _FakeResp:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def json(self, content_type: object = None) -> Any:
        return self._payload


class _FakeSession:
    def __init__(self, payloads: dict[str, Any]) -> None:
        self._payloads = payloads
        self.asked: list[str] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def get(self, url: str, **kw: Any) -> _FakeResp:
        symbol = kw["params"]["symbol"]
        self.asked.append(symbol)
        return _FakeResp(self._payloads.get(symbol, {"data": None}))


def _payload(bids: list, asks: list) -> dict:
    return {"data": {"b": bids, "a": asks, "s": "X", "u": 1}}


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apex_books, "_REQUEST_PACE_SEC", 0.0)


def _wire(monkeypatch: pytest.MonkeyPatch, payloads: dict[str, Any]) -> _FakeSession:
    session = _FakeSession(payloads)
    monkeypatch.setattr(apex_books.aiohttp, "ClientSession", lambda: session)
    return session


class TestSweep:
    @pytest.mark.asyncio
    async def test_one_request_per_symbol(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(
            monkeypatch,
            {
                "BTCUSDT": _payload([["100", "2"]], [["101", "1"]]),
                "ETHUSDT": _payload([["10", "5"]], [["11", "5"]]),
            },
        )

        books = await ApexBookSweep().snapshot(["BTCUSDT", "ETHUSDT"])

        assert session.asked == ["BTCUSDT", "ETHUSDT"]
        assert ApexBookSweep.bid_ask(books["BTCUSDT"]) == (100.0, 101.0)

    @pytest.mark.asyncio
    async def test_bids_are_sorted_rather_than_trusted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(
            monkeypatch,
            {"BTCUSDT": _payload([["98", "1"], ["100", "2"], ["99", "1"]], [["101", "1"]])},
        )

        books = await ApexBookSweep().snapshot(["BTCUSDT"])

        assert [price for price, _ in books["BTCUSDT"][0]] == [100.0, 99.0, 98.0]

    @pytest.mark.asyncio
    async def test_a_bare_book_is_an_answer_and_an_unreadable_one_is_not(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _wire(
            monkeypatch,
            {
                "BTCUSDT": _payload([["100", "2"]], [["101", "1"]]),
                "THINUSDT": _payload([], [["1", "1"]]),
                "BAREUSDT": _payload([], []),
                "DEADUSDT": {"data": None},
            },
        )

        books = await ApexBookSweep().snapshot(["BTCUSDT", "THINUSDT", "BAREUSDT", "DEADUSDT"])

        assert sorted(books) == ["BAREUSDT", "BTCUSDT", "THINUSDT"]
        assert ApexBookSweep.depth_usd(books["BAREUSDT"], 1.0) == 0.0
        assert ApexBookSweep.depth_usd(books["THINUSDT"], 1.0) == 0.0

    @pytest.mark.asyncio
    async def test_malformed_levels_are_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(
            monkeypatch,
            {"BTCUSDT": _payload([["100", "2"], ["x", "1"], ["99"], [None, "1"], ["0", "5"]], [["101", "1"]])},
        )

        books = await ApexBookSweep().snapshot(["BTCUSDT"])

        assert books["BTCUSDT"][0] == [(100.0, 2.0)]

    @pytest.mark.asyncio
    async def test_no_symbols_means_no_requests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, {})

        assert await ApexBookSweep().snapshot([]) == {}
        assert session.asked == []


class TestCache:
    @pytest.mark.asyncio
    async def test_one_sweep_serves_the_whole_cycle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A second sweep would be another 174 requests."""
        session = _wire(monkeypatch, {"BTCUSDT": _payload([["100", "2"]], [["101", "1"]])})
        sweep = ApexBookSweep()

        first = await sweep.snapshot(["BTCUSDT"])
        second = await sweep.snapshot(["BTCUSDT"])

        assert first == second
        assert session.asked == ["BTCUSDT"]

    @pytest.mark.asyncio
    async def test_a_sweep_that_found_nothing_is_not_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Caching an empty result for 30s would blind the next cycle too."""
        _wire(monkeypatch, {"BTCUSDT": {"data": None}})
        sweep = ApexBookSweep()

        assert await sweep.snapshot(["BTCUSDT"]) == {}
        assert sweep.cached() == {}

    @pytest.mark.asyncio
    async def test_cached_spends_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, {"BTCUSDT": _payload([["100", "2"]], [["101", "1"]])})
        sweep = ApexBookSweep()

        assert sweep.cached() == {}
        await sweep.snapshot(["BTCUSDT"])
        assert len(sweep.cached()) == 1
        assert len(session.asked) == 1
