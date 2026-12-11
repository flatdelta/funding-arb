"""The bot's halt file, shared through a bind mount, with ownership."""

from __future__ import annotations

import contextlib
from pathlib import Path


MARKER = "guardian:"


class GuardianHaltFile:
    def __init__(self, path: str | Path, *, marker: str = MARKER) -> None:
        self._path = Path(path)
        self._marker = marker

    @property
    def path(self) -> Path:
        return self._path

    def _content(self) -> str | None:
        try:
            return self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def owned(self) -> bool:
        content = self._content()
        return content is not None and content.startswith(self._marker)

    def ensure(self, reason: str) -> bool:
        content = self._content()
        if content is not None and not content.startswith(self._marker):
            # Somebody else's halt is already in force; leave their reason alone.
            return False
        text = reason if reason.startswith(self._marker) else f"{self._marker} {reason}"
        if content == text:
            return False
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(text, encoding="utf-8")
        return content is None

    def release(self) -> bool:
        if not self.owned():
            return False
        with contextlib.suppress(FileNotFoundError):
            self._path.unlink()
        return True
