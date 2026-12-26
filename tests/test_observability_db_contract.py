"""The sql_exporter's SQL may reference only the contract views."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import yaml


_REPO = Path(__file__).resolve().parents[1]
_COLLECTORS = _REPO / "observability" / "exporters" / "sql_exporter" / "collectors"


def _views_of(migration: Path) -> dict[str, str]:
    spec = importlib.util.spec_from_file_location(migration.stem, migration)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return dict(module._VIEWS)


def _contract_views() -> dict[str, str]:
    bot = _views_of(_REPO / "bot/infrastructure/persistence/migrations/versions/0012_api_read_views.py")
    # 0013 is the current full-set DDL (0012 renamed v_obs_ to v_api_, 0013
    # added the transfer cost columns): one read contract per dataset, shared
    # by this exporter and the API.
    treasury = _views_of(
        _REPO / "treasury/infrastructure/persistence/migrations/versions/0017_intent_entry_outcome.py"
    )
    return {**bot, **treasury}


def _collector_queries() -> list[tuple[str, str]]:
    out = []
    for f in sorted(_COLLECTORS.glob("*.collector.yml")):
        cfg = yaml.safe_load(f.read_text())
        out.extend((f"{f.name}:{metric['metric_name']}", metric["query"]) for metric in cfg.get("metrics", []))
    return out


def test_every_from_clause_names_a_contract_view() -> None:
    views = _contract_views()

    for name, query in _collector_queries():
        tables = re.findall(r"\bFROM\s+([a-zA-Z_][a-zA-Z0-9_]*)", query, re.IGNORECASE)
        assert tables, f"{name}: no FROM clause found"
        for table in tables:
            assert table.startswith(("v_api_", "v_obs_")), (
                f"{name} reads {table!r} - base tables are off limits; "
                f"go through a contract view (migrations 0012 / 0011)"
            )
            assert table in views, (
                f"{name} reads {table!r}, which no migration declares - "
                f"the view and the collector must change in the same commit"
            )


def test_a_query_over_the_capital_snapshots_is_bounded_by_time() -> None:
    """The table only grows."""
    capital = [(name, q) for name, q in _collector_queries() if "v_api_treasury_capital" in q]

    assert capital
    for name, query in capital:
        reads = len(re.findall(r"\bFROM\s+v_api_treasury_capital\b", query, re.IGNORECASE))
        bounds = len(re.findall(r"\bcreated_at\s*>=\s*now\(\)\s*-\s*interval\b", query, re.IGNORECASE))
        assert reads == bounds, f"{name}: {reads} reads of the snapshots, {bounds} of them bounded by created_at"


def test_every_referenced_column_exists_in_the_view_ddl() -> None:
    """Word-level check: any identifier the query uses that looks like a column must appear in the DDL
    of some view it reads.
    """
    views = _contract_views()
    sql_words = {
        "select",
        "from",
        "where",
        "group",
        "by",
        "order",
        "and",
        "or",
        "not",
        "as",
        "count",
        "sum",
        "min",
        "max",
        "coalesce",
        "extract",
        "epoch",
        "now",
        "interval",
        "cnt",
        "age",
        "pnl",
        "state",
        "hours",
        "hour",
    }

    for name, query in _collector_queries():
        tables = re.findall(r"\bFROM\s+([a-zA-Z_][a-zA-Z0-9_]*)", query, re.IGNORECASE)
        ddl = " ".join(views[t] for t in tables if t in views).lower()
        # String LITERALS are venue vocabulary ('in_flight'), not columns.
        stripped = re.sub(r"'[^']*'", " ", query.lower())
        # OUTPUT aliases (as venue_pair) and subquery names are ours, not the
        # view's - the guard checks what we READ, not what we emit.
        aliases = set(re.findall(r"\bas\s+([a-z_][a-z0-9_]*)", stripped))
        identifiers = set(re.findall(r"[a-z_][a-z0-9_]*", stripped)) - aliases
        columns = {
            w for w in identifiers if "_" in w and not w.startswith(("v_api_", "v_obs_")) and w not in sql_words
        }
        missing = {c for c in columns if c not in ddl}
        assert not missing, f"{name} references columns absent from its views' DDL: {sorted(missing)}"
