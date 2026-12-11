"""Tests for the per-symbol open-interest sweep."""

from __future__ import annotations

from typing import Any

import pytest

from data_daemon.infrastructure.exchanges import open_interest_sweep as mod
from data_daemon.infrastructure.exchanges.open_interest_sweep import OpenInterestSweep


class _Resp:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def __aenter__(self) -> _Resp:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def json(self, content_type: object = None) -> Any:
        return self._payload


class _Session:
    def __init__(self, payloads: dict[str, Any]) -> None:
        self._payloads = payloads
        self.asked: list[str] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def get(self, url: str, **kw: Any) -> _Resp:
        symbol = kw["params"]["symbol"]
        self.asked.append(symbol)
        return _Resp(self._payloads.get(symbol, {}))


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_WORKERS", 2)


def _wire(monkeypatch: pytest.MonkeyPatch, payloads: dict[str, Any]) -> _Session:
    session = _Session(payloads)
    monkeypatch.setattr(mod.aiohttp, "ClientSession", lambda: session)
    return session


class _Recorder:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def info(self, event: str, **kw: Any) -> None:
        self.events.append((event, kw.get("markets"), kw.get("of")))

    def debug(self, *a: Any, **kw: Any) -> None:
        pass


def _sweep(unit: str = "usd") -> OpenInterestSweep:
    return OpenInterestSweep("fake", "https://venue/openInterest", pace_sec=0.0, unit=unit)


# This cycle's mids, for the base-token tests.
_MIDS = {"BTCUSDT": 60000.0, "ETHUSDT": 2000.0}


class TestSweep:
    @pytest.mark.asyncio
    async def test_one_request_per_symbol(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, {"BTCUSDT": {"openInterest": "100.5"}, "ETHUSDT": {"openInterest": "20"}})

        values = await _sweep().snapshot(["BTCUSDT", "ETHUSDT"])

        assert values == {"BTCUSDT": 100.5, "ETHUSDT": 20.0}
        assert sorted(session.asked) == ["BTCUSDT", "ETHUSDT"]

    @pytest.mark.asyncio
    async def test_a_base_token_venue_converts_inside(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The unit is a venue fact, so it is a constructor argument and the multiply happens in one
        place.
        """
        _wire(monkeypatch, {"BTCUSDT": {"openInterest": "111071.496"}})

        values = await _sweep(unit="base").snapshot(["BTCUSDT"], mids=_MIDS)

        assert values["BTCUSDT"] == pytest.approx(111071.496 * 60000.0)

    @pytest.mark.asyncio
    async def test_a_usd_venue_returns_the_venues_number(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """bingx answers 573,405,664 for BTC - already dollars."""
        _wire(monkeypatch, {"BTCUSDT": {"openInterest": "573405664.3"}})

        values = await _sweep(unit="usd").snapshot(["BTCUSDT"], mids=_MIDS)

        assert values["BTCUSDT"] == pytest.approx(573405664.3)

    @pytest.mark.asyncio
    async def test_a_base_token_venue_without_mids_is_refused(self) -> None:
        """Returning base tokens into a USD column is exactly the confusion the parameter exists to
        prevent - fail before the request, not after the write.
        """
        with pytest.raises(ValueError, match="mids"):
            await _sweep(unit="base").snapshot(["BTCUSDT"])

    @pytest.mark.asyncio
    async def test_a_symbol_without_a_mid_is_omitted_not_misreported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, {"BTCUSDT": {"openInterest": "100"}, "ETHUSDT": {"openInterest": "50"}})

        values = await _sweep(unit="base").snapshot(["BTCUSDT", "ETHUSDT"], mids={"ETHUSDT": 2000.0})

        assert values == {"ETHUSDT": 100000.0}

    def test_an_unknown_unit_is_refused_at_construction(self) -> None:
        with pytest.raises(ValueError, match="unit"):
            OpenInterestSweep("fake", "https://venue/oi", unit="contracts")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [{}, {"openInterest": None}, {"openInterest": "nonsense"}, [], None],
        ids=["empty", "null", "garbage", "not-an-object", "nothing"],
    )
    async def test_a_symbol_the_venue_will_not_answer_for_is_absent(
        self, monkeypatch: pytest.MonkeyPatch, payload: Any
    ) -> None:
        """123 of binance's 803 answer this way - delisted, or never on this endpoint."""
        _wire(monkeypatch, {"BTCUSDT": payload})

        assert await _sweep().snapshot(["BTCUSDT"]) == {}

    @pytest.mark.asyncio
    async def test_zero_open_interest_is_not_recorded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, {"BTCUSDT": {"openInterest": "0"}})

        assert await _sweep().snapshot(["BTCUSDT"]) == {}

    @pytest.mark.asyncio
    async def test_a_shortfall_is_reported_not_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, {"BTCUSDT": {"openInterest": "1"}})
        sweep = _sweep()
        sweep._log = _Recorder()

        await sweep.snapshot(["BTCUSDT", "GONEUSDT"])

        assert sweep._log.events == [("open_interest_missing", 1, 2)]

    @pytest.mark.asyncio
    async def test_no_symbols_means_no_requests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, {})

        assert await _sweep().snapshot([]) == {}
        assert session.asked == []


class TestPayloadShape:
    """The number is not in the same place, nor in the same unit, on every venue: binance answers flat
    and in base tokens, bingx wraps everything in `data` and answers in USD.
    """

    @pytest.mark.asyncio
    async def test_a_nested_payload_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, {"BTC-USDT": {"code": 0, "data": {"openInterest": "573405664.3"}}})
        sweep = OpenInterestSweep(
            "bingx", "https://venue/oi", pace_sec=0.0, payload_path=("data", "openInterest"), unit="usd"
        )

        assert (await sweep.snapshot(["BTC-USDT"]))["BTC-USDT"] == pytest.approx(573405664.3)

    @pytest.mark.asyncio
    async def test_a_missing_branch_is_absent_not_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, {"BTC-USDT": {"code": 100400, "msg": "error"}})
        sweep = OpenInterestSweep(
            "bingx", "https://venue/oi", pace_sec=0.0, payload_path=("data", "openInterest"), unit="usd"
        )

        assert await sweep.snapshot(["BTC-USDT"]) == {}

    @pytest.mark.asyncio
    async def test_the_flat_shape_is_still_the_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, {"BTCUSDT": {"openInterest": "111071.496"}})

        assert (await _sweep().snapshot(["BTCUSDT"]))["BTCUSDT"] == pytest.approx(111071.496)


class TestCache:
    @pytest.mark.asyncio
    async def test_one_sweep_serves_the_cycle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A second sweep would be another 800 requests."""
        session = _wire(monkeypatch, {"BTCUSDT": {"openInterest": "1"}})
        sweep = _sweep()

        first = await sweep.snapshot(["BTCUSDT"])
        second = await sweep.snapshot(["BTCUSDT"])

        assert first == second
        assert session.asked == ["BTCUSDT"]

    @pytest.mark.asyncio
    async def test_a_sweep_that_found_nothing_is_not_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _wire(monkeypatch, {"BTCUSDT": {}})
        sweep = _sweep()

        assert await sweep.snapshot(["BTCUSDT"]) == {}
        assert sweep.cached() == {}

    @pytest.mark.asyncio
    async def test_cached_spends_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _wire(monkeypatch, {"BTCUSDT": {"openInterest": "1"}})
        sweep = _sweep()

        assert sweep.cached() == {}
        await sweep.snapshot(["BTCUSDT"])
        assert sweep.cached() == {"BTCUSDT": 1.0}
        assert len(session.asked) == 1


class TestKeyVocabularies:
    @pytest.mark.asyncio
    async def test_mids_in_a_foreign_vocabulary_are_refused(self) -> None:
        """binance keys by native id, aster by symbol."""
        sweep = _sweep(unit="base")

        with pytest.raises(ValueError, match="no keys"):
            await sweep.snapshot(["BTCUSDT"], mids={"BTC-USDT-SWAP": 60000.0})
