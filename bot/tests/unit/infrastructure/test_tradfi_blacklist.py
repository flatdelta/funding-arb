"""Tests for the venue-agnostic, hot-reloadable TradFi blacklist."""

from __future__ import annotations

import json
import os
from pathlib import Path

from bot.infrastructure.exchanges.tradfi_blacklist import (
    DEFAULT_TRADFI_SYMBOLS,
    TradfiBlacklist,
    default_tradfi_blacklist,
)


def _bump_mtime(path: Path, *, by: float = 10.0) -> None:
    """Force a distinct mtime so maybe_reload() sees a change (writes within the same filesystem-clock
    tick can otherwise share an mtime).
    """
    st = path.stat()
    os.utime(path, (st.st_atime, st.st_mtime + by))


class TestSeeding:
    def test_seeds_default_when_file_absent(self, tmp_path: Path) -> None:
        p = tmp_path / "tradfi.json"
        bl = TradfiBlacklist(path=p)
        assert p.exists()
        assert bl.current() == DEFAULT_TRADFI_SYMBOLS
        # File content matches the default
        assert set(json.loads(p.read_text())) == set(DEFAULT_TRADFI_SYMBOLS)

    def test_does_not_overwrite_existing_file(self, tmp_path: Path) -> None:
        p = tmp_path / "tradfi.json"
        p.write_text(json.dumps(["FOOUSDT", "BARUSDT"]))
        bl = TradfiBlacklist(path=p)
        assert bl.current() == frozenset({"FOOUSDT", "BARUSDT"})
        # Untouched
        assert set(json.loads(p.read_text())) == {"FOOUSDT", "BARUSDT"}


class TestMembership:
    def test_contains_and_current(self, tmp_path: Path) -> None:
        p = tmp_path / "tradfi.json"
        p.write_text(json.dumps(["nvdausdt", " spyusdt "]))  # normalised: upper + strip
        bl = TradfiBlacklist(path=p)
        assert "NVDAUSDT" in bl
        assert "SPYUSDT" in bl
        assert "BTCUSDT" not in bl
        assert bl.current() == frozenset({"NVDAUSDT", "SPYUSDT"})


class TestHotReload:
    def test_reloads_on_mtime_change(self, tmp_path: Path) -> None:
        p = tmp_path / "tradfi.json"
        p.write_text(json.dumps(["AAAUSDT"]))
        bl = TradfiBlacklist(path=p)
        assert bl.current() == frozenset({"AAAUSDT"})
        # Operator edits the file (adds a freshly-listed tradfi symbol)
        p.write_text(json.dumps(["AAAUSDT", "BBBUSDT"]))
        _bump_mtime(p)
        bl.maybe_reload()
        assert bl.current() == frozenset({"AAAUSDT", "BBBUSDT"})

    def test_no_reload_when_mtime_unchanged(self, tmp_path: Path) -> None:
        p = tmp_path / "tradfi.json"
        p.write_text(json.dumps(["AAAUSDT"]))
        bl = TradfiBlacklist(path=p)
        loaded_mtime = bl._mtime  # mtime the provider loaded at
        # Rewrite content but restore the mtime the provider already saw, so
        # maybe_reload() takes the unchanged-mtime early return.
        p.write_text(json.dumps(["ZZZUSDT"]))
        assert loaded_mtime is not None
        os.utime(p, (p.stat().st_atime, loaded_mtime))
        bl.maybe_reload()
        assert bl.current() == frozenset({"AAAUSDT"})  # not reloaded

    def test_missing_file_keeps_current(self, tmp_path: Path) -> None:
        p = tmp_path / "tradfi.json"
        p.write_text(json.dumps(["AAAUSDT"]))
        bl = TradfiBlacklist(path=p)
        p.unlink()
        bl.maybe_reload()  # stat() raises OSError -> keep current
        assert bl.current() == frozenset({"AAAUSDT"})

    def test_bad_json_keeps_current(self, tmp_path: Path) -> None:
        p = tmp_path / "tradfi.json"
        p.write_text(json.dumps(["AAAUSDT"]))
        bl = TradfiBlacklist(path=p)
        p.write_text("{ not valid json")
        _bump_mtime(p)
        bl.maybe_reload()  # ValueError -> keep current
        assert bl.current() == frozenset({"AAAUSDT"})

    def test_non_list_shape_keeps_current(self, tmp_path: Path) -> None:
        p = tmp_path / "tradfi.json"
        p.write_text(json.dumps(["AAAUSDT"]))
        bl = TradfiBlacklist(path=p)
        p.write_text(json.dumps({"symbols": ["BBBUSDT"]}))  # dict, not list
        _bump_mtime(p)
        bl.maybe_reload()  # bad shape -> keep current
        assert bl.current() == frozenset({"AAAUSDT"})


class TestDefaults:
    def test_default_set_non_empty_and_known_symbols(self) -> None:
        assert len(DEFAULT_TRADFI_SYMBOLS) > 0
        for sym in ("NVDAUSDT", "SPYUSDT", "XAUUSDT", "MRVLUSDT", "EURUSDUSDT"):
            assert sym in DEFAULT_TRADFI_SYMBOLS
        assert "BTCUSDT" not in DEFAULT_TRADFI_SYMBOLS

    def test_singleton_returns_same_instance(self) -> None:
        a = default_tradfi_blacklist()
        b = default_tradfi_blacklist()
        assert a is b
