"""PendingDelistingsFile - per-venue announced-delisting set."""

from __future__ import annotations

import json

from bot.domain.value_objects.symbol import Exchange, Symbol
from bot.infrastructure.market_data.delisting_blacklist import PendingDelistingsFile


def _write(path, payload) -> None:
    path.write_text(json.dumps(payload))


class TestBlocks:
    def test_membership_is_per_venue_not_global(self, tmp_path):
        # A symbol bitget is removing is still a good leg on binance - the
        # TradFi list is a global policy, this one is a per-venue fact.
        path = tmp_path / "delisting_symbols.json"
        _write(path, {"bitget": {"ALPINEUSDT": {"ann_id": "1"}}})
        pd = PendingDelistingsFile(path)

        assert pd.blocks(Symbol("ALPINEUSDT"), Exchange("bitget")) is True
        assert pd.blocks(Symbol("ALPINEUSDT"), Exchange("binance")) is False
        assert pd.blocks(Symbol("BTCUSDT"), Exchange("bitget")) is False

    def test_absent_file_means_no_blocks(self, tmp_path):
        pd = PendingDelistingsFile(tmp_path / "nope.json")

        assert pd.blocks(Symbol("XUSDT"), Exchange("binance")) is False
        # Second call exercises the logged-once path.
        assert pd.blocks(Symbol("XUSDT"), Exchange("binance")) is False

    def test_hot_reload_picks_up_new_entries(self, tmp_path):
        path = tmp_path / "delisting_symbols.json"
        _write(path, {"binance": {}})
        pd = PendingDelistingsFile(path)
        assert pd.blocks(Symbol("VANRYUSDT"), Exchange("binance")) is False

        import os
        import time

        _write(path, {"binance": {"VANRYUSDT": {"ann_id": "2"}}})
        os.utime(path, (time.time() + 5, time.time() + 5))  # force a distinct mtime

        assert pd.blocks(Symbol("VANRYUSDT"), Exchange("binance")) is True

    def test_malformed_file_keeps_previous_set(self, tmp_path):
        path = tmp_path / "delisting_symbols.json"
        _write(path, {"okx": {"AERGOUSDT": {"ann_id": "3"}}})
        pd = PendingDelistingsFile(path)
        assert pd.blocks(Symbol("AERGOUSDT"), Exchange("okx")) is True

        import os
        import time

        path.write_text("{broken")
        os.utime(path, (time.time() + 5, time.time() + 5))

        assert pd.blocks(Symbol("AERGOUSDT"), Exchange("okx")) is True  # last good set survives

    def test_file_deleted_after_load_keeps_last_set(self, tmp_path):
        path = tmp_path / "delisting_symbols.json"
        _write(path, {"gate": {"VANRYUSDT": {"ann_id": "4"}}})
        pd = PendingDelistingsFile(path)
        path.unlink()

        assert pd.blocks(Symbol("VANRYUSDT"), Exchange("gate")) is True

    def test_non_dict_venue_payloads_are_skipped(self, tmp_path):
        path = tmp_path / "delisting_symbols.json"
        _write(path, {"binance": ["not", "a", "dict"], "okx": {"OMUSDT": {}}})
        pd = PendingDelistingsFile(path)

        assert pd.blocks(Symbol("OMUSDT"), Exchange("okx")) is True
        assert pd.blocks(Symbol("NOTUSDT"), Exchange("binance")) is False
