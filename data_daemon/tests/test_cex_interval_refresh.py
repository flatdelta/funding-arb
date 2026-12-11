"""Per-tick interval refresh for out-of-band CEX sources."""

from __future__ import annotations

import pytest

from data_daemon.infrastructure.exchanges.ccxt_cex_source import (
    BinanceCexSource,
    BitgetCexSource,
    BybitCexSource,
    OkxCexSource,
)


class _FakeBinanceExchange:
    def __init__(self, interval: int = 1) -> None:
        self.funding_info_calls = 0
        self.reload_calls = 0
        self._interval = interval

    async def fapiPublicGetFundingInfo(self) -> list[dict]:  # noqa: N802 - mirrors ccxt method name
        self.funding_info_calls += 1
        return [{"symbol": "STGUSDT", "fundingIntervalHours": self._interval}]

    async def load_markets(self, reload: bool = False) -> None:
        self.reload_calls += 1


class _FakeBitgetExchange:
    def __init__(self, *, reload_to: int = 1, fail_reload: bool = False) -> None:
        self.reload_calls = 0
        self._reload_to = reload_to
        self._fail_reload = fail_reload
        self.markets = {
            "STG/USDT:USDT": {
                "swap": True,
                "linear": True,
                "settle": "USDT",
                "info": {"fundInterval": "8"},
            }
        }

    async def load_markets(self, reload: bool = False) -> None:
        self.reload_calls += 1
        if self._fail_reload:
            raise RuntimeError("network blip")
        self.markets["STG/USDT:USDT"]["info"]["fundInterval"] = str(self._reload_to)


@pytest.mark.asyncio
async def test_binance_refresh_recalls_funding_info_without_reload() -> None:
    src = BinanceCexSource()
    fake = _FakeBinanceExchange(interval=1)
    src._exchange = fake  # type: ignore[assignment]

    await src._maybe_refresh_intervals()

    assert fake.funding_info_calls == 1  # fresh fundingInfo call
    assert fake.reload_calls == 0  # binance override skips markets reload
    assert src._prefetched_intervals["STGUSDT"] == 1


@pytest.mark.asyncio
async def test_bitget_refresh_reloads_markets_and_picks_up_new_interval() -> None:
    src = BitgetCexSource()
    fake = _FakeBitgetExchange(reload_to=1)
    src._exchange = fake  # type: ignore[assignment]

    await src._maybe_refresh_intervals()

    assert fake.reload_calls == 1  # markets reloaded for fresh metadata
    assert src._prefetched_intervals["STGUSDT"] == 1  # picked up 8h -> 1h


@pytest.mark.asyncio
async def test_refresh_suppresses_reload_failure() -> None:
    src = BitgetCexSource()
    fake = _FakeBitgetExchange(fail_reload=True)
    src._exchange = fake  # type: ignore[assignment]

    # A transient reload failure must not break the funding tick; the stale
    # metadata (8h) is still read from the cached markets.
    await src._maybe_refresh_intervals()

    assert fake.reload_calls == 1
    assert src._prefetched_intervals["STGUSDT"] == 8


@pytest.mark.asyncio
async def test_reload_failure_is_logged_not_swallowed() -> None:
    """Surviving a failed reload is right; doing it silently is not."""
    src = BitgetCexSource()
    src._exchange = _FakeBitgetExchange(fail_reload=True)  # type: ignore[assignment]

    logged: list[tuple[str, dict]] = []
    src._log = type(  # type: ignore[assignment]
        "_CaptureLog",
        (),
        {
            "warning": lambda _self, event, **kw: logged.append((event, kw)),
            "info": lambda _self, event, **kw: None,
            "debug": lambda _self, event, **kw: None,
        },
    )()

    await src._maybe_refresh_intervals()

    assert [e for e, _ in logged] == ["interval_refresh_reload_failed"]
    _, fields = logged[0]
    assert fields["exchange"] == "bitget"
    assert fields["exc_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_bybits_word_is_reported_as_coming_from_the_markets_snapshot() -> None:
    """bybit's inline `interval` is ccxt reading the cached markets dict, so it is exactly as fresh as
    the last successful reload.
    """
    src = BybitCexSource()

    value, source = src._venue_statement_sourced({"interval": "8h"}, "COTIUSDT")
    assert (value, source) == (8, "payload_interval")

    # Silence is not a statement, and must not be dressed up as one.
    value, source = src._venue_statement_sourced({}, "COTIUSDT")
    assert value is None
    assert source == "silent"

    # Out-of-band answers are distinguishable from payload ones.
    src._prefetched_intervals["COTIUSDT"] = 1
    value, source = src._venue_statement_sourced({}, "COTIUSDT")
    assert (value, source) == (1, "prefetched")


@pytest.mark.asyncio
async def test_inline_source_is_not_refreshed() -> None:
    # OKX resolves intervals inline from the live funding response (no
    # _prefetch_intervals override and interval_from_market_metadata=False), so
    # the per-tick refresh must skip it entirely - even touching _exchange here
    # would raise, proving the no-op path.
    src = OkxCexSource()

    class _Boom:
        async def load_markets(self, reload: bool = False) -> None:
            raise AssertionError("inline source must not refresh intervals")

    src._exchange = _Boom()  # type: ignore[assignment]

    await src._maybe_refresh_intervals()  # no-op, no raise


class _FakeBybitExchange:
    def __init__(self) -> None:
        self.reload_calls = 0

    async def load_markets(self, reload: bool = False) -> None:
        self.reload_calls += 1


@pytest.mark.asyncio
async def test_bybit_inline_metadata_source_reloads_markets() -> None:
    # Bybit carries the interval inline in the funding response, but ccxt sources
    # it from the cached markets metadata, so it goes stale just like the
    # metadata venues. interval_from_market_metadata=True forces the per-tick
    # markets reload even though bybit has no _prefetch_intervals override.
    src = BybitCexSource()
    fake = _FakeBybitExchange()
    src._exchange = fake  # type: ignore[assignment]

    await src._maybe_refresh_intervals()

    assert fake.reload_calls == 1  # markets reloaded so inline interval stays fresh
