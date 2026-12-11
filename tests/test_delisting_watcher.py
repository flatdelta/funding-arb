"""The script lives outside the package tree, so it is loaded by path."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest


def _load_module():
    path = Path(__file__).resolve().parents[1] / "scripts/recon/detect_delisting_announcements.py"
    spec = importlib.util.spec_from_file_location("delisting_watcher", path)
    mod = importlib.util.module_from_spec(spec)
    # Python 3.14 dataclasses resolve deferred annotations through
    # sys.modules[cls.__module__]; register before executing.
    sys.modules["delisting_watcher"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def watcher():
    return _load_module()


NOW_MS = int(datetime.now(UTC).timestamp() * 1000)


# Title extraction


class TestExtractSymbols:
    def test_comma_separated_ticker_list(self, watcher):
        got = watcher.extract_symbols("Binance Will Delist ACX, HFT, PIVX, PYR, VANRY, VIC on 2026-08-17")
        assert got == frozenset({"ACXUSDT", "HFTUSDT", "PIVXUSDT", "PYRUSDT", "VANRYUSDT", "VICUSDT"})

    def test_explicit_perp_symbol(self, watcher):
        got = watcher.extract_symbols("Binance Futures Will Delist USDⓈ-M AERGOUSDT Perpetual Contract")
        assert "AERGOUSDT" in got

    def test_prose_words_are_not_tickers(self, watcher):
        assert watcher.extract_symbols("Notice of Removal of Spot Trading Pairs - 2026-08-14") == frozenset()

    def test_venue_names_and_quotes_are_stopped(self, watcher):
        got = watcher.extract_symbols("KUCOIN Will Delist USDT Margin PAIRS")
        assert got == frozenset()


# Status adapters: normalisation to the dataset canon


class TestStatusNormalisation:
    def test_binance_settling_future_usdt_only(self, watcher, monkeypatch):
        payload = {
            "symbols": [
                {
                    "symbol": "AAAUSDT",
                    "baseAsset": "AAA",
                    "quoteAsset": "USDT",
                    "contractType": "PERPETUAL",
                    "status": "SETTLING",
                    "deliveryDate": NOW_MS + 86_400_000,
                },
                # already settled - past date must not block (dead, not pending)
                {
                    "symbol": "OLDUSDT",
                    "baseAsset": "OLD",
                    "quoteAsset": "USDT",
                    "contractType": "PERPETUAL",
                    "status": "SETTLING",
                    "deliveryDate": NOW_MS - 86_400_000,
                },
                # a settling USDC twin is not our USDT leg
                {
                    "symbol": "AAAUSDC",
                    "baseAsset": "AAA",
                    "quoteAsset": "USDC",
                    "contractType": "PERPETUAL",
                    "status": "SETTLING",
                    "deliveryDate": NOW_MS + 86_400_000,
                },
                {
                    "symbol": "BTCUSDT",
                    "baseAsset": "BTC",
                    "quoteAsset": "USDT",
                    "contractType": "PERPETUAL",
                    "status": "TRADING",
                    "deliveryDate": 4133404800000,
                },
            ]
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        assert watcher.status_binance() == {"AAAUSDT": f"SETTLING, delivery {NOW_MS + 86_400_000}"}

    def test_bybit_delivery_time_usdt_only(self, watcher, monkeypatch):
        payload = {
            "result": {
                "list": [
                    {
                        "symbol": "AAAUSDT",
                        "baseCoin": "AAA",
                        "quoteCoin": "USDT",
                        "contractType": "LinearPerpetual",
                        "deliveryTime": str(NOW_MS + 1000),
                        "status": "Trading",
                    },
                    {
                        "symbol": "AAAPERP",
                        "baseCoin": "AAA",
                        "quoteCoin": "USDC",
                        "contractType": "LinearPerpetual",
                        "deliveryTime": str(NOW_MS + 1000),
                        "status": "Trading",
                    },
                    {
                        "symbol": "BTCUSDT",
                        "baseCoin": "BTC",
                        "quoteCoin": "USDT",
                        "contractType": "LinearPerpetual",
                        "deliveryTime": "0",
                        "status": "Trading",
                    },
                ]
            }
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        got = watcher.status_bybit()
        assert list(got) == ["AAAUSDT"]

    def test_okx_coin_margined_twin_is_ignored(self, watcher, monkeypatch):
        payload = {
            "data": [
                {"instId": "AAA-USDT-SWAP", "state": "suspend", "expTime": ""},
                {"instId": "AAA-USD-SWAP", "state": "suspend", "expTime": ""},
                {"instId": "BTC-USDT-SWAP", "state": "live", "expTime": ""},
            ]
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        assert watcher.status_okx() == {"AAAUSDT": "state suspend, expTime -"}

    def test_kucoin_xbt_maps_to_btc_and_coin_margined_skipped(self, watcher, monkeypatch):
        payload = {
            "data": [
                {"symbol": "XBTUSDTM", "baseCurrency": "XBT", "quoteCurrency": "USDT", "status": "Paused"},
                {"symbol": "XBTUSDM", "baseCurrency": "XBT", "quoteCurrency": "USD", "status": "Paused"},
                {"symbol": "ETHUSDTM", "baseCurrency": "ETH", "quoteCurrency": "USDT", "status": "Open"},
            ]
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        assert watcher.status_kucoin() == {"BTCUSDT": "status Paused"}

    def test_edgex_names_carry_no_usdt_and_keep_relist_suffix(self, watcher, monkeypatch):
        # Real shapes: BTCUSD, BNB2USD (re-listed v2 contract).
        payload = {
            "data": {
                "contractList": [
                    {"contractName": "BTCUSD", "enableOpenPosition": False},
                    {"contractName": "BNB2USD", "enableOpenPosition": False},
                    {"contractName": "ETHUSD", "enableOpenPosition": True},
                ]
            }
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        got = watcher.status_edgex()
        assert got == {"BTCUSDT": "enableOpenPosition=false", "BNB2USDT": "enableOpenPosition=false"}

    def test_extended_usd_quote_and_k_prefix(self, watcher, monkeypatch):
        payload = {
            "data": [
                {"name": "kDOGS-USD", "status": "REDUCE_ONLY"},
                {"name": "AAA-USD", "status": "DELISTED"},
                {"name": "BTC-USD", "status": "ACTIVE"},
            ]
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        got = watcher.status_extended()
        assert got == {"kDOGSUSDT": "status REDUCE_ONLY", "AAAUSDT": "status DELISTED"}

    def test_backpack_usdc_perp_names(self, watcher, monkeypatch):
        payload = [
            {"symbol": "AAA_USDC_PERP", "marketType": "PERP", "orderBookState": "Closed"},
            {"symbol": "BTC_USDC_PERP", "marketType": "PERP", "orderBookState": "Open"},
            {"symbol": "AAA_USDC", "marketType": "SPOT", "orderBookState": "Closed"},
        ]
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        assert watcher.status_backpack() == {"AAAUSDT": "orderBookState Closed"}

    def test_gate_mexc_bingx_htx_suffix_discipline(self, watcher, monkeypatch):
        monkeypatch.setattr(
            watcher,
            "_get_json",
            lambda url, timeout=30.0: [
                {"name": "AAA_USDT", "in_delisting": True},
                {"name": "BTC_USDT", "in_delisting": False},
            ],
        )
        assert watcher.status_gate() == {"AAAUSDT": "in_delisting"}

        monkeypatch.setattr(
            watcher,
            "_get_json",
            lambda url, timeout=30.0: {
                "data": [
                    {"symbol": "AAA_USDT", "state": 3},
                    {"symbol": "AAA_USD", "state": 3},
                    {"symbol": "BTC_USDT", "state": 0},
                ]
            },
        )
        assert watcher.status_mexc() == {"AAAUSDT": "state 3"}

        monkeypatch.setattr(
            watcher,
            "_get_json",
            lambda url, timeout=30.0: {
                "data": [
                    {"symbol": "AAA-USDT", "apiStateOpen": "false", "status": 1},
                    {"symbol": "AAA-USDC", "apiStateOpen": "false", "status": 1},
                    {"symbol": "BTC-USDT", "apiStateOpen": "true", "status": 1},
                ]
            },
        )
        assert watcher.status_bingx() == {"AAAUSDT": "apiStateOpen=false (status 1)"}

        monkeypatch.setattr(
            watcher,
            "_get_json",
            lambda url, timeout=30.0: {
                "data": [
                    {"contract_code": "AAA-USDT", "contract_status": 3},
                    {"contract_code": "BTC-USDT", "contract_status": 1},
                ]
            },
        )
        assert watcher.status_htx() == {"AAAUSDT": "contract_status 3"}


# run(): state, dedupe, two-zeros, rebuild-vs-sticky


@pytest.fixture
def sandbox(watcher, tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "BLACKLIST_PATH", tmp_path / "delisting_symbols.json")
    monkeypatch.setattr(watcher, "STATE_PATH", tmp_path / "state.json")
    return watcher


def _ann(watcher, venue, ann_id, title):
    return watcher.Announcement(venue, ann_id, title)


class TestRun:
    def test_new_announcement_lands_with_provenance_and_dedupes(self, sandbox, monkeypatch):
        w = sandbox
        anns = [_ann(w, "binance", "1", "Binance Futures Will Delist AERGOUSDT Perpetual")]
        monkeypatch.setattr(w, "FETCHERS", {"binance": lambda: anns})
        monkeypatch.setattr(w, "STATUS_FETCHERS", {})

        assert w.run(write=True) == 1
        blacklist = w._load(w.BLACKLIST_PATH)
        entry = blacklist["binance"]["AERGOUSDT"]
        assert entry["ann_id"] == "1" and "AERGOUSDT" in entry["title"]

        # Second run: same announcement, no new work.
        assert w.run(write=True) == 0

    def test_a_failing_venue_is_recorded_not_silent(self, sandbox, monkeypatch):
        w = sandbox

        def boom():
            raise TimeoutError("venue flaked")

        monkeypatch.setattr(w, "FETCHERS", {"kucoin": boom, "binance": lambda: []})
        monkeypatch.setattr(w, "STATUS_FETCHERS", {"htx": boom})

        w.run(write=True)

        state = w._load(w.STATE_PATH)
        assert "TimeoutError" in state["status"]["kucoin"]["last_error"]
        assert state["status"]["binance"]["last_error"] is None
        assert "TimeoutError" in state["status_probe"]["htx"]["last_error"]

    def test_status_entries_rebuild_and_lift_while_announcements_stay_sticky(self, sandbox, monkeypatch):
        w = sandbox
        monkeypatch.setattr(
            w, "FETCHERS", {"binance": lambda: [_ann(w, "binance", "1", "Delist AERGOUSDT Perpetual")]}
        )
        blocked = {"AAAUSDT": "SETTLING"}
        monkeypatch.setattr(w, "STATUS_FETCHERS", {"binance": lambda: dict(blocked)})
        w.run(write=True)
        first = w._load(w.BLACKLIST_PATH)["binance"]
        assert first["AAAUSDT"]["source"] == "status"
        assert "source" not in first["AERGOUSDT"]  # announcement provenance shape

        # The venue restores AAAUSDT: its status block lifts itself; the sticky
        # announcement entry survives.
        blocked.clear()
        monkeypatch.setattr(w, "FETCHERS", {"binance": lambda: []})
        w.run(write=True)
        second = w._load(w.BLACKLIST_PATH)["binance"]
        assert "AAAUSDT" not in second
        assert "AERGOUSDT" in second

    def test_status_never_overwrites_an_announcement_entry(self, sandbox, monkeypatch):
        w = sandbox
        monkeypatch.setattr(w, "FETCHERS", {"gate": lambda: [_ann(w, "gate", "9", "Delist VANRYUSDT")]})
        monkeypatch.setattr(w, "STATUS_FETCHERS", {"gate": lambda: {"VANRYUSDT": "in_delisting"}})

        w.run(write=True)

        entry = w._load(w.BLACKLIST_PATH)["gate"]["VANRYUSDT"]
        assert entry["ann_id"] == "9"  # richer provenance wins

    def test_dry_run_writes_nothing(self, sandbox, monkeypatch):
        w = sandbox
        monkeypatch.setattr(w, "FETCHERS", {"binance": lambda: [_ann(w, "binance", "1", "Delist AERGOUSDT")]})
        monkeypatch.setattr(w, "STATUS_FETCHERS", {})

        w.run(write=False)

        assert not w.BLACKLIST_PATH.exists()
        assert not w.STATE_PATH.exists()


class TestMsFuture:
    def test_future_past_and_garbage(self, watcher):
        assert watcher._ms_future(NOW_MS + 60_000) is True
        assert watcher._ms_future(NOW_MS - 60_000) is False
        assert watcher._ms_future(None) is False
        assert watcher._ms_future("garbage") is False


class TestNewVenueAdapters:
    def test_bitget_symbol_status(self, watcher, monkeypatch):
        payload = {
            "data": [
                {"symbol": "AAAUSDT", "symbolStatus": "limit_open"},
                {"symbol": "BTCUSDT", "symbolStatus": "normal"},
            ]
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        assert watcher.status_bitget() == {"AAAUSDT": "symbolStatus limit_open"}

    def test_dydx_final_settlement_blocks_initializing_does_not(self, watcher, monkeypatch):
        payload = {
            "markets": {
                "MATIC-USD": {"status": "FINAL_SETTLEMENT"},
                "AAA-USD": {"status": "CANCEL_ONLY"},
                "BTC-USD": {"status": "ACTIVE"},
                "NEW-USD": {"status": "INITIALIZING"},
            }
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        got = watcher.status_dydx()
        assert got == {"MATICUSDT": "status FINAL_SETTLEMENT", "AAAUSDT": "status CANCEL_ONLY"}

    def test_apex_cross_symbol_name_is_already_canonical(self, watcher, monkeypatch):
        payload = {
            "data": {
                "contractConfig": {
                    "perpetualContract": [
                        {"crossSymbolName": "AAAUSDT", "enableOpenPosition": False},
                        {"crossSymbolName": "BTCUSDT", "enableOpenPosition": True},
                    ]
                }
            }
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        assert watcher.status_apex() == {"AAAUSDT": "enableOpenPosition=false"}

    def test_coinw_bare_base_names(self, watcher, monkeypatch):
        payload = {
            "data": [
                {"name": "AAA", "status": "pretest"},
                {"name": "BTC", "status": "online"},
            ]
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        assert watcher.status_coinw() == {"AAAUSDT": "status pretest"}

    def test_lighter_inactive_books(self, watcher, monkeypatch):
        payload = {
            "order_books": [
                {"symbol": "GOOGL", "status": "inactive"},
                {"symbol": "XRP", "status": "active"},
            ]
        }
        monkeypatch.setattr(watcher, "_get_json", lambda url, timeout=30.0: payload)
        assert watcher.status_lighter() == {"GOOGLUSDT": "status inactive"}

    def test_bybit_follows_the_cursor_across_pages(self, watcher, monkeypatch):
        pages = {
            "": {
                "result": {
                    "list": [
                        {
                            "symbol": "AAAUSDT",
                            "baseCoin": "AAA",
                            "quoteCoin": "USDT",
                            "contractType": "LinearPerpetual",
                            "deliveryTime": str(NOW_MS + 1000),
                            "status": "Trading",
                        },
                    ],
                    "nextPageCursor": "p2",
                }
            },
            "p2": {
                "result": {
                    "list": [
                        {
                            "symbol": "BBBUSDT",
                            "baseCoin": "BBB",
                            "quoteCoin": "USDT",
                            "contractType": "LinearPerpetual",
                            "deliveryTime": str(NOW_MS + 1000),
                            "status": "Trading",
                        },
                    ],
                    "nextPageCursor": "",
                }
            },
        }

        def fake_get(url, timeout=30.0):
            cursor = url.split("cursor=")[1] if "cursor=" in url else ""
            return pages[cursor]

        monkeypatch.setattr(watcher, "_get_json", fake_get)
        got = watcher.status_bybit()
        # The second page's instrument must not be lost to the 1000 cap.
        assert set(got) == {"AAAUSDT", "BBBUSDT"}
