from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from guardian.application.settings import GuardianSettings


def test_from_json_parses_decimals_tuples_and_ignores_unknown(tmp_path: Path) -> None:
    cfg = tmp_path / "g.json"
    cfg.write_text(
        json.dumps(
            {
                "_comment": "ignored",
                "venues": ["aster", "okx"],
                "qty_rel_tolerance": 0.01,
                "flatten_max_notional_usd": "250",
                "escalate_after_polls": 2,
                "flatten_enabled": True,
            }
        )
    )
    s = GuardianSettings.from_json(cfg)
    assert s.venues == ("aster", "okx")
    assert s.qty_rel_tolerance == Decimal("0.01")
    assert s.flatten_max_notional_usd == Decimal("250")
    assert s.escalate_after_polls == 2 and s.flatten_enabled is True
    assert s.abs_usd_tolerance == Decimal("5")  # default kept


def test_from_dict_without_venues_keeps_the_default() -> None:
    assert GuardianSettings.from_dict({"poll_interval_sec": 5}).venues == ()


def test_with_bot_venues_unions_and_keeps_order() -> None:
    s = GuardianSettings(venues=("phemex", "aster"))
    merged = s.with_bot_venues({"trading_dex": ["aster", "lighter"], "trading_cex": ["okx"]})
    assert merged.venues == ("phemex", "aster", "lighter", "okx")
    assert s.venues == ("phemex", "aster")  # frozen: original untouched


def test_with_bot_venues_tolerates_missing_keys() -> None:
    assert GuardianSettings(venues=("a",)).with_bot_venues({}).venues == ("a",)


@pytest.mark.parametrize(
    "field",
    [
        "escalate_after_polls",
        "halt_after_polls",
        "blind_halt_after_polls",
        "flatten_after_polls",
        "churn_threshold",
        "poll_interval_sec",
    ],
)
def test_counts_must_be_positive(field: str) -> None:
    with pytest.raises(ValueError):
        GuardianSettings(**{field: 0})


def test_repo_config_loads_and_covers_every_live_venue() -> None:
    root = Path(__file__).resolve().parents[2]
    s = GuardianSettings.from_json(root / "config_guardian.json")
    live = json.loads((root / "config.live.json").read_text())
    traded = set(live.get("trading_dex", [])) | set(live.get("trading_cex", []))
    assert traded <= set(s.venues), f"live venues not in config_guardian.json: {sorted(traded - set(s.venues))}"
    assert s.flatten_enabled is False, "flatten stays disarmed until the live smoke passes"
    assert s.halt_file_path == "data_ccxt/halt_live"
