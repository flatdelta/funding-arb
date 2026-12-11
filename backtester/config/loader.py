"""Backtester-local raw config loader."""

from __future__ import annotations

from pathlib import Path

import orjson


__all__ = ["load_config"]


def load_config(path: str | Path) -> dict:
    """Parse `path` as JSON and return the resulting dict."""
    return dict(orjson.loads(Path(path).read_bytes()))
