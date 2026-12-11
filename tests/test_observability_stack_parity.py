"""Guards for the observability stack's seams."""

from __future__ import annotations

import re
from pathlib import Path

import yaml


_REPO = Path(__file__).resolve().parents[1]
_OBS = _REPO / "observability"

_LABEL_DICTIONARY = ("compose_project", "compose_service")


def _compose() -> dict:
    return yaml.safe_load((_OBS / "docker-compose.yml").read_text())


def test_scrape_targets_are_declared_compose_services() -> None:
    """A renamed service must fail here, in the same commit - not as a silent up==0 discovered whenever
    someone next opens vmui.
    """
    services = set(_compose()["services"])
    scrape = yaml.safe_load((_OBS / "victoria-metrics" / "scrape.yml").read_text())

    referenced: set[str] = set()
    for job in scrape["scrape_configs"]:
        # /probe jobs: the URL targets are exporter params; the service that
        # must exist is the relabel __address__ replacement.
        replaced = False
        for rule in job.get("relabel_configs", []):
            if rule.get("target_label") == "__address__" and rule.get("replacement"):
                referenced.add(rule["replacement"].split(":")[0])
                replaced = True
        if replaced:
            continue
        for static in job.get("static_configs", []):
            for target in static.get("targets", []):
                referenced.add(str(target).split(":")[0])

    unknown = referenced - services
    assert not unknown, f"scrape.yml targets services the compose file does not declare: {sorted(unknown)}"


def test_the_label_dictionary_is_shared_by_both_pipelines() -> None:
    scrape_text = (_OBS / "victoria-metrics" / "scrape.yml").read_text()
    alloy_text = (_OBS / "alloy" / "config.alloy").read_text()

    for label in _LABEL_DICTIONARY:
        assert label in scrape_text, f"metrics pipeline lost the {label!r} label"
        assert label in alloy_text, f"logs pipeline lost the {label!r} label"


def test_every_published_port_is_loopback_only() -> None:
    for name, service in _compose()["services"].items():
        for port in service.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), (
                f"{name} publishes {port!r} beyond loopback - exposure of the "
                f"observability plane is an operator decision, not a compose edit"
            )


def test_the_datasource_uids_stay_pinned() -> None:
    """Rules-as-code reference datasources by uid; a fresh uid would orphan every provisioned rule
    silently.
    """
    ds = yaml.safe_load((_OBS / "grafana" / "provisioning" / "datasources" / "datasources.yml").read_text())

    uids = {d["uid"] for d in ds["datasources"]}

    assert uids == {"vm", "vl"}


def test_dashboards_reference_only_pinned_datasources() -> None:
    for dashboard in (_OBS / "grafana" / "dashboards").rglob("*.json"):
        text = dashboard.read_text()
        for match in re.finditer(r'"datasource":\s*\{[^}]*"uid":\s*"([^"]+)"', text):
            uid = match.group(1)
            assert uid in {"vm", "vl"}, f"{dashboard.name} references unpinned datasource uid {uid!r}"


def test_alert_rules_are_mounted_flat_into_the_alerting_dir() -> None:
    compose = _compose()
    mounts = compose["services"]["grafana"]["volumes"]

    rule_files = {f.name for f in (_OBS / "grafana/provisioning/alerting/rules").glob("*.yml")}
    mounted = {m.split(":")[1].rsplit("/", 1)[-1] for m in mounts if "/alerting/" in m.split(":")[1]}

    missing = rule_files - mounted
    assert not missing, f"rule files present but never mounted flat: {sorted(missing)}"


def test_the_contact_point_is_rendered_not_committed() -> None:
    """The token must not enter git."""
    alerting = _OBS / "grafana/provisioning/alerting"

    assert (alerting / "contact-points.yml.tpl").exists()
    assert not (alerting / "contact-points.yml").exists(), (
        "a committed contact-points.yml would carry the bot token into git"
    )
    ignored = (_OBS / ".gitignore").read_text()
    assert "secrets/" in ignored
