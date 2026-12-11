"""Backpack's REST book sweep - the venue facts worth pinning."""

from __future__ import annotations

import pytest

from data_daemon.infrastructure.exchanges.backpack_books import BackpackBookSweep


def _book(bids: list[tuple[float, float]], asks: list[tuple[float, float]]):
    return (bids, asks)


class TestTouch:
    def test_bids_arrive_ascending_so_the_touch_is_taken_by_value(self) -> None:
        # The venue returns the WORST bid first.
        book = _book(bids=[(61173.0, 1.0), (62000.0, 1.0), (63064.9, 1.0)], asks=[(63065.1, 1.0), (64000.0, 1.0)])
        assert BackpackBookSweep.bid_ask(book) == (63064.9, 63065.1)

    def test_one_sided_book_has_no_touch(self) -> None:
        assert BackpackBookSweep.bid_ask(_book(bids=[(100.0, 1.0)], asks=[])) == (0.0, 0.0)

    def test_crossed_book_has_no_touch(self) -> None:
        assert BackpackBookSweep.bid_ask(_book(bids=[(101.0, 1.0)], asks=[(100.0, 1.0)])) == (0.0, 0.0)


class TestDepth:
    def test_counts_only_levels_inside_the_band(self) -> None:
        # mid 100.5, band 1% -> [99.495, 101.505].
        book = _book(
            bids=[(90.0, 10.0), (100.0, 2.0)],
            asks=[(101.0, 3.0), (110.0, 10.0)],
        )
        assert BackpackBookSweep.depth_usd(book, 1.0) == pytest.approx(100.0 * 2 + 101.0 * 3)

    def test_no_touch_means_no_depth(self) -> None:
        assert BackpackBookSweep.depth_usd(_book(bids=[], asks=[(100.0, 1.0)]), 1.0) == 0.0


class TestSweep:
    @pytest.mark.asyncio
    async def test_a_market_that_answers_nothing_is_absent_not_zero(self, monkeypatch) -> None:
        sweep = BackpackBookSweep()

        async def _one(_self, _session, market):
            return _book([(100.0, 1.0)], [(101.0, 1.0)]) if market == "SOL_USDC_PERP" else None

        monkeypatch.setattr(BackpackBookSweep, "_one", _one)
        monkeypatch.setattr("data_daemon.infrastructure.exchanges.backpack_books._REQUEST_PACE_SEC", 0)

        books = await sweep.snapshot(["SOL_USDC_PERP", "DEAD_USDC_PERP"])

        assert set(books) == {"SOL_USDC_PERP"}

    @pytest.mark.asyncio
    async def test_second_call_within_the_ttl_spends_no_request(self, monkeypatch) -> None:
        # Funding, prices and liquidity all want the same snapshot; on 84
        # markets a second sweep would be 84 wasted requests.
        sweep = BackpackBookSweep()
        calls = []

        async def _one(_self, _session, market):
            calls.append(market)
            return _book([(100.0, 1.0)], [(101.0, 1.0)])

        monkeypatch.setattr(BackpackBookSweep, "_one", _one)
        monkeypatch.setattr("data_daemon.infrastructure.exchanges.backpack_books._REQUEST_PACE_SEC", 0)

        await sweep.snapshot(["SOL_USDC_PERP"])
        await sweep.snapshot(["SOL_USDC_PERP"])

        assert calls == ["SOL_USDC_PERP"]
        assert sweep.cached()

    @pytest.mark.asyncio
    async def test_empty_market_list_costs_nothing(self) -> None:
        assert await BackpackBookSweep().snapshot([]) == {}


class TestMixinWiring:
    """The map the depth sweep is handed must not be empty."""

    def test_backpack_selects_its_usdc_perps(self) -> None:
        from data_daemon.infrastructure.exchanges.ccxt_cex_source import BackpackCexSource

        src = BackpackCexSource.__new__(BackpackCexSource)

        class _Ex:
            markets = {
                "SOL/USDC:USDC": {"swap": True, "linear": True, "id": "SOL_USDC_PERP"},
                "BTC/USDC:USDC": {"swap": True, "linear": True, "id": "BTC_USDC_PERP"},
                "SOL/USDC": {"swap": False, "linear": True, "id": "SOL_USDC"},  # spot
            }

        src._exchange = _Ex()  # type: ignore[attr-defined]

        ids = src._market_ids()

        assert ids == {"SOL_USDC_PERP": "SOLUSDT", "BTC_USDC_PERP": "BTCUSDT"}

    def test_the_base_selector_would_have_selected_nothing(self) -> None:
        # The bug, stated as a fact about the base class rather than a story in
        # a comment: without the override, zero markets.
        from data_daemon.infrastructure.exchanges.ccxt_cex_source import CcxtCexSource

        assert not CcxtCexSource._is_target_market(
            type("S", (), {"_exchange": type("E", (), {"markets": {}})()})(), "SOL/USDC:USDC"
        )


class _FakeResp:
    def __init__(self, payload, status: int = 200) -> None:
        self._payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def json(self, content_type=None):
        return self._payload


class _FakeSession:
    def __init__(self, payloads: dict) -> None:
        self._payloads = payloads
        self.asked: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def get(self, url: str, **kw):
        market = kw["params"]["symbol"]
        self.asked.append(market)
        value = self._payloads.get(market)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, _FakeResp):
            return value
        return _FakeResp(value)


def _wire(monkeypatch, payloads: dict):
    from data_daemon.infrastructure.exchanges import backpack_books

    session = _FakeSession(payloads)
    monkeypatch.setattr(backpack_books.aiohttp, "ClientSession", lambda: session)
    monkeypatch.setattr(backpack_books, "_REQUEST_PACE_SEC", 0.0)
    return session


class TestOneRequest:
    @pytest.mark.asyncio
    async def test_parses_a_real_shaped_payload(self, monkeypatch) -> None:
        _wire(monkeypatch, {"SOL_USDC_PERP": {"bids": [["100", "2"]], "asks": [["101", "3"]]}})
        books = await BackpackBookSweep().snapshot(["SOL_USDC_PERP"])
        assert BackpackBookSweep.bid_ask(books["SOL_USDC_PERP"]) == (100.0, 101.0)

    @pytest.mark.asyncio
    async def test_non_200_and_garbage_and_transport_errors_are_absent_markets(self, monkeypatch) -> None:
        # Three failure shapes are absent; a one-sided book is an answer about
        # the market and stays, measured, at depth 0.
        _wire(
            monkeypatch,
            {
                "A_USDC_PERP": _FakeResp(None, status=429),
                "B_USDC_PERP": ["not", "a", "dict"],
                "C_USDC_PERP": RuntimeError("connection reset"),
                "D_USDC_PERP": {"bids": [["1", "1"]], "asks": []},  # one-sided
                "E_USDC_PERP": {"bids": [["100", "1"]], "asks": [["101", "1"]]},
            },
        )
        books = await BackpackBookSweep().snapshot(
            ["A_USDC_PERP", "B_USDC_PERP", "C_USDC_PERP", "D_USDC_PERP", "E_USDC_PERP"]
        )
        assert set(books) == {"D_USDC_PERP", "E_USDC_PERP"}
        assert BackpackBookSweep.depth_usd(books["D_USDC_PERP"], 1.0) == 0.0


class TestLevelParsing:
    def test_levels_drop_malformed_rows_and_non_positive_sizes(self) -> None:
        from data_daemon.infrastructure.exchanges.backpack_books import _levels

        raw = [["100", "2"], ["bad", "x"], ["101"], "junk", ["102", "0"], ["0", "5"], None]
        assert _levels(raw) == [(100.0, 2.0)]

    def test_levels_of_non_list_is_empty(self) -> None:
        from data_daemon.infrastructure.exchanges.backpack_books import _levels

        assert _levels({"not": "a list"}) == []

    def test_to_float_swallows_garbage(self) -> None:
        from data_daemon.infrastructure.exchanges.backpack_books import _to_float

        assert _to_float(None) is None
        assert _to_float("nope") is None
        assert _to_float("1.5") == 1.5


class TestSweepAllFailed:
    @pytest.mark.asyncio
    async def test_a_sweep_with_zero_books_does_not_poison_the_cache(self, monkeypatch) -> None:
        # Every market failing must not overwrite a previous good cache with
        # emptiness - the TTL keeps serving the last real read.
        _wire(monkeypatch, {"A_USDC_PERP": RuntimeError("down")})
        sweep = BackpackBookSweep()
        assert await sweep.snapshot(["A_USDC_PERP"]) == {}
        assert sweep.cached() == {}
