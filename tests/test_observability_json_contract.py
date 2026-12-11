"""The json_exporter's JSONPaths may name only fields the API DTOs carry."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import yaml

from api.system_view.presentation.dtos import (
    BotHealthResponse,
    FreshnessItem,
    FreshnessResponse,
    GateStateResponse,
    HeartbeatResponse,
    RateBudgetItem,
)
from shared.json_contracts import (
    HaltSwitchSnapshot,
    KillSwitchSnapshot,
    PreLiqSnapshot,
)


_CONFIG = Path(__file__).resolve().parents[1] / "observability/exporters/json_exporter/config.yml"

# Every module must appear here; an unmapped module would be checked by
# nothing, which is the silent-empty shape this file exists to prevent - and it
# nearly happened when bot_gates and daemon_freshness were added.
_MODULE_TO_DTO = {
    "bot_health": (BotHealthResponse,),
    # rate_budget is a LIST of records, so its module walks .rate_budget[*] and
    # then reads RateBudgetItem fields - same shape as daemon_freshness below.
    "daemon_health": (HeartbeatResponse, RateBudgetItem),
    # The gate DTO types the BLOCKS (kill_switch: dict[str, object]) but not
    # their keys - those are typed one layer down, in the shared contract the
    # bot writes.
    "bot_gates": (
        GateStateResponse,
        KillSwitchSnapshot,
        HaltSwitchSnapshot,
        PreLiqSnapshot,
    ),
    # The array module walks .items[*] and then reads FreshnessItem fields.
    "daemon_freshness": (FreshnessResponse, FreshnessItem),
}


def _paths_of(module_cfg: dict) -> set[str]:
    fields: set[str] = set()
    for metric in module_cfg.get("metrics", []):
        sources = [
            metric.get("path", ""),
            *metric.get("labels", {}).values(),
            *metric.get("values", {}).values(),
        ]
        for raw in sources:
            fields.update(re.findall(r"\.([a-zA-Z_][a-zA-Z0-9_]*)", str(raw)))
    return fields


def test_every_module_is_mapped_to_a_dto() -> None:
    """An unmapped module is a module nothing checks."""
    cfg = yaml.safe_load(_CONFIG.read_text())

    unmapped = set(cfg["modules"]) - set(_MODULE_TO_DTO)

    assert not unmapped, (
        f"json_exporter modules with no DTO mapping: {sorted(unmapped)} - "
        f"add them to _MODULE_TO_DTO or they are guarded by nothing"
    )


def test_every_jsonpath_names_a_dto_field() -> None:
    cfg = yaml.safe_load(_CONFIG.read_text())

    for module_name, dtos in _MODULE_TO_DTO.items():
        module_cfg = cfg["modules"][module_name]
        known: set[str] = set()
        for dto in dtos:
            # pydantic DTOs expose model_fields; the shared contracts are plain
            # dataclasses.
            known |= set(getattr(dto, "model_fields", None) or {f.name for f in dataclasses.fields(dto)})
        unknown = _paths_of(module_cfg) - known
        assert not unknown, (
            f"json_exporter module {module_name!r} reads fields no mapped "
            f"DTO carries: {sorted(unknown)} - the DTO and this config "
            f"must change in the same commit"
        )


def test_rate_budget_writer_fields_are_pinned_to_the_dto() -> None:
    """RateBudgetEntry (what the daemon writes) == RateBudgetItem minus ``venue`` (what the API
    serves).
    """
    import dataclasses

    from shared.json_contracts import RateBudgetEntry

    entry_fields = {f.name for f in dataclasses.fields(RateBudgetEntry)}
    dto_fields = set(RateBudgetItem.model_fields)
    assert entry_fields | {"venue"} == dto_fields
