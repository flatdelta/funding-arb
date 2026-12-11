"""Per-source freshness check based on file mtime."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from api.system_view.domain.views import FreshnessReport


# Conservative defaults - overridable via constructor. Funding samples are
# collected every 15 minutes; a 30-minute threshold gives one missed cycle of
# headroom.
DEFAULT_THRESHOLDS_SECONDS: dict[str, int] = {
    "funding": 30 * 60,
    "liquidity": 75 * 60,
    "prices": 75 * 60,
}


class FreshnessCalculator:
    def __init__(
        self,
        sources: Mapping[str, Path],
        thresholds_seconds: Mapping[str, int] | None = None,
    ) -> None:
        self._sources = dict(sources)
        self._thresholds = dict(thresholds_seconds or DEFAULT_THRESHOLDS_SECONDS)

    def evaluate(self, now: datetime | None = None) -> list[FreshnessReport]:
        anchor = now if now is not None else datetime.now(UTC)
        out: list[FreshnessReport] = []
        for source, path in self._sources.items():
            threshold = self._thresholds.get(source, DEFAULT_THRESHOLDS_SECONDS["funding"])
            mtime_ts = _latest_mtime(path)
            if mtime_ts is None:
                out.append(
                    FreshnessReport(
                        source=source,
                        path=str(path),
                        age_seconds=None,
                        threshold_seconds=threshold,
                        status="missing",
                    )
                )
                continue
            mtime = datetime.fromtimestamp(mtime_ts, tz=UTC)
            age = (anchor - mtime).total_seconds()
            status = "ok" if age <= threshold else "degraded"
            out.append(
                FreshnessReport(
                    source=source,
                    path=str(path),
                    age_seconds=age,
                    threshold_seconds=threshold,
                    status=status,
                )
            )
        return out


def _latest_mtime(path: Path) -> float | None:
    """Return the most recent modification time of `path` or any descendant parquet file. None when the
    path doesn't exist or the dataset has no fragments yet.
    """
    if not path.exists():
        return None
    if path.is_file():
        return path.stat().st_mtime
    # Directory (parquet dataset root) - walk fragments and pick the latest.
    latest: float | None = None
    for parquet_file in path.rglob("*.parquet"):
        m = parquet_file.stat().st_mtime
        if latest is None or m > latest:  # pragma: no cover - branch trivially true on first fragment
            latest = m
    return latest
