"""The configured taker rates the friction report prices unrecorded fees at."""

from __future__ import annotations

from pathlib import Path

import orjson

from api.trading_view.infrastructure.taker_fees import TakerFeeRegistry


def _config(tmp_path: Path, payload: object, name: str = "config.json") -> Path:
    path = tmp_path / name
    path.write_bytes(orjson.dumps(payload))
    return path


def test_reads_both_blocks_with_cex_taking_precedence(tmp_path: Path) -> None:
    path = _config(
        tmp_path,
        {
            "dex_taker_fees": {"aster": 0.00045, "lighter": 0.0},
            "cex_taker_fees": {"binance": 0.0004, "aster": 0.0009},
        },
    )
    rates = TakerFeeRegistry({"live": path}).for_mode("live")
    assert rates == {"aster": 0.0009, "lighter": 0.0, "binance": 0.0004}


def test_zero_is_kept_but_a_rebate_or_a_typo_is_dropped(tmp_path: Path) -> None:
    path = _config(
        tmp_path,
        {"dex_taker_fees": {"lighter": 0.0, "weird": -0.0002, "typo": "0.0005", "flag": True}},
    )
    assert TakerFeeRegistry({"live": path}).for_mode("live") == {"lighter": 0.0}


def test_unknown_mode_and_missing_file_yield_no_rates(tmp_path: Path) -> None:
    registry = TakerFeeRegistry({"live": tmp_path / "not_here.json"})
    assert registry.for_mode("live") == {}
    assert registry.for_mode("dry_run") == {}


def test_rates_are_reread_when_the_config_changes(tmp_path: Path) -> None:
    path = _config(tmp_path, {"cex_taker_fees": {"binance": 0.0004}})
    registry = TakerFeeRegistry({"live": path})
    assert registry.for_mode("live") == {"binance": 0.0004}

    import os

    path.write_bytes(orjson.dumps({"cex_taker_fees": {"binance": 0.0006}}))
    os.utime(path, ns=(0, 1))  # force a distinct mtime, not a same-nanosecond rewrite
    assert registry.for_mode("live") == {"binance": 0.0006}
