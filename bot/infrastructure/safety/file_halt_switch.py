"""Implements HaltSwitch via presence of a halt file on disk. File contents (when present) store the
reason for audit.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path


class FileHaltSwitch:
    """Implements HaltSwitch via a sentinel file on disk."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    async def is_halted(self) -> bool:
        return self._path.exists()

    async def halt(self, *, reason: str) -> None:
        # Ensure parent dir exists (e.g. /opt/bot/state/halt)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(reason or "halted", encoding="utf-8")

    async def resume(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            # Already resumed: idempotent no-op.
            self._path.unlink()

    async def reason(self) -> str | None:
        try:
            content = self._path.read_text(encoding="utf-8").strip()
            return content or "halted"
        except FileNotFoundError:
            return None
        except OSError:  # pragma: no cover - permission/IO error reading reason file
            return "halted (unreadable reason file)"

    # Operational helper

    @property
    def path(self) -> Path:
        """Filesystem path of the halt file. Exposed for operator-facing Telegram output, never for
        callers doing their own I/O.
        """
        return self._path


def default_halt_path() -> str:
    """Conventional location. Callers override via config."""
    return os.environ.get("FUNDING_ARB_HALT_FILE", "halt")


class MakerHaltSwitch(FileHaltSwitch): ...
