"""The rate-budget board: the venue's counter, read instead of guessed."""

from __future__ import annotations

from data_daemon.application.rate_budget import (
    RateBudgetBoard,
    read_budget,
)


class TestReadingTheCounter:
    def test_binance_reports_used_weight(self) -> None:
        reading = read_budget("binance", {"x-mbx-used-weight-1m": "777"})

        assert reading is not None
        assert reading.used == 777.0
        assert reading.limit == 2400.0
        assert 0.32 < reading.pct < 0.33

    def test_gate_reports_remaining_and_its_own_limit(self) -> None:
        reading = read_budget(
            "gate",
            {"x-gate-ratelimit-requests-remain": "198", "x-gate-ratelimit-limit": "200"},
        )

        assert reading is not None
        assert reading.used == 2.0
        assert reading.limit == 200.0

    def test_bitget_reports_remaining_against_a_documented_limit(self) -> None:
        reading = read_budget("bitget", {"x-mbx-used-remain-limit": "19"})

        assert reading is not None
        assert reading.used == 1.0
        assert reading.limit == 20.0

    def test_header_case_does_not_matter(self) -> None:
        """aiohttp and ccxt disagree about header casing; the venue's counter must not depend on which
        library relayed it.
        """
        assert read_budget("binance", {"X-MBX-USED-WEIGHT-1M": "100"}) is not None

    def test_an_unmetered_venue_reads_as_nothing(self) -> None:
        """bybit and okx send no counter; inventing one would turn a telemetry gap into a number
        somebody trusts.
        """
        assert read_budget("bybit", {"x-mbx-used-weight-1m": "777"}) is None

    def test_missing_headers_read_as_nothing(self) -> None:
        assert read_budget("binance", None) is None
        assert read_budget("binance", {}) is None

    def test_garbage_reads_as_nothing(self) -> None:
        assert read_budget("binance", {"x-mbx-used-weight-1m": "lots"}) is None

    def test_headers_without_the_counter_read_as_nothing(self) -> None:
        assert read_budget("binance", {"content-type": "application/json"}) is None

    def test_a_futile_record_stores_nothing(self) -> None:
        board = RateBudgetBoard()

        assert board.record("bybit", {"x-mbx-used-weight-1m": "777"}) is None
        assert board.snapshot() is None


class TestTheHold:
    def test_past_the_reserve_holds(self) -> None:
        board = RateBudgetBoard(reserve_pct=0.70)
        board.record("binance", {"x-mbx-used-weight-1m": "1700"})  # 71%

        assert board.should_hold("binance")

    def test_under_the_reserve_does_not(self) -> None:
        board = RateBudgetBoard(reserve_pct=0.70)
        board.record("binance", {"x-mbx-used-weight-1m": "1104"})  # the measured live peak, 46%

        assert not board.should_hold("binance")

    def test_no_reading_never_holds(self) -> None:
        board = RateBudgetBoard()

        assert not board.should_hold("bybit")

    def test_the_snapshot_is_heartbeat_shaped(self) -> None:
        board = RateBudgetBoard()
        board.record("binance", {"x-mbx-used-weight-1m": "777"})

        snap = board.snapshot()

        assert snap is not None
        assert snap["binance"]["used"] == 777.0
        assert snap["binance"]["limit"] == 2400.0
        assert snap["binance"]["pct"] == 32.4
        assert "at" in snap["binance"]

    def test_an_empty_board_publishes_nothing(self) -> None:
        assert RateBudgetBoard().snapshot() is None


class TestTypeGarbage:
    def test_a_non_string_header_value_reads_as_nothing(self) -> None:
        """aiohttp multidicts sometimes surface odd types; None must not crash the float parse."""
        assert read_budget("binance", {"x-mbx-used-weight-1m": None}) is None


class TestThroughTheRetryWrapper:
    def test_the_wrapper_passes_the_accessor_through(self) -> None:
        from data_daemon.infrastructure.exchanges.retrying_source import RetryingSource

        class _Src:
            exchange_name = "binance"

            def last_response_headers(self) -> dict:
                return {"x-mbx-used-weight-1m": "777"}

        wrapped = RetryingSource(_Src())
        accessor = getattr(wrapped, "last_response_headers", None)

        assert callable(accessor)
        board = RateBudgetBoard()
        assert board.record("binance", accessor()) is not None
