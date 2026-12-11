"""Every alert rule must carry its paid precedent."""

from __future__ import annotations

from pathlib import Path

import yaml


_RULES = Path(__file__).resolve().parents[1] / "observability/grafana/provisioning/alerting/rules"

_ALLOWED_DATASOURCES = {"vm", "vl", "__expr__"}


def _rules() -> list[tuple[str, dict]]:
    out = []
    for f in sorted(_RULES.glob("*.yml")):
        cfg = yaml.safe_load(f.read_text())
        for group in cfg.get("groups", []):
            out.extend((f"{f.name}:{r['title']}", r) for r in group.get("rules", []))
    return out


def _tombstones() -> set[str]:
    out: set[str] = set()
    for f in sorted(_RULES.glob("*.yml")):
        cfg = yaml.safe_load(f.read_text())
        out.update(d["uid"] for d in cfg.get("deleteRules", []))
    return out


def test_rules_exist_at_all() -> None:
    assert len(_rules()) >= 5, "the alert list is not a stub"


def test_every_query_uses_pinned_datasources() -> None:
    for name, rule in _rules():
        for query in rule.get("data", []):
            uid = query.get("datasourceUid")
            assert uid in _ALLOWED_DATASOURCES, (
                f"{name}: datasourceUid {uid!r} is not pinned (vm/vl/__expr__) - "
                f"rules-as-code die silently on unpinned uids"
            )


def test_a_deleted_rule_is_not_also_declared() -> None:
    """Removing a rule from a file does not delete it - Grafana keeps provisioned rules until a
    deleteRules tombstone says otherwise, and `td-kill-switch` kept evaluating after its own
    removal.
    """
    declared = {r.get("uid") for _, r in _rules()}

    resurrected = declared & _tombstones()

    assert not resurrected, (
        f"uids both declared and tombstoned: {sorted(resurrected)} - "
        f"pick one; a buried rule stays buried for a documented reason"
    )


def test_a_rule_that_pages_on_nodata_debounces() -> None:
    """NoData is not the same fact as a breach."""
    offenders = [
        name
        for name, rule in _rules()
        if rule.get("noDataState") == "Alerting" and str(rule.get("for", "0s")) in ("0s", "0", "")
    ]

    assert not offenders, (
        f"pages on a single missing scrape: {offenders} - give it a `for`, "
        f"or NoData and a real breach page identically"
    )
