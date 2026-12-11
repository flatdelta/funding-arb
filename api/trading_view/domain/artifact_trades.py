"""Trades excluded from the dashboard - the guard-era artifact registry."""

from __future__ import annotations


# mode -> position_ids whose trades the dashboard does not count.
ARTIFACT_POSITION_IDS: dict[str, frozenset[str]] = {
    "dry_run": frozenset(
        {
            "51540a46-e370-4898-b222-e674f9b893e7",
            "551dd7db-ceb8-49be-b3d6-4d29fa6632e3",
        }
    ),
}


def artifact_sql_filter(mode: str, column: str = "position_id") -> str:
    """A ``and <column> NOT IN (...)`` clause for this mode, or ""."""
    ids = ARTIFACT_POSITION_IDS.get(mode)
    if not ids:
        return ""
    quoted = ", ".join(f"'{i}'" for i in sorted(ids))
    return f"AND {column} NOT IN ({quoted})"
