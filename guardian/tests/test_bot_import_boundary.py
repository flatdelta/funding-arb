"""Guard: guardian imports from ``bot`` only via ``infrastructure/bot_adapters.py``."""

from __future__ import annotations

import ast
from pathlib import Path


_ROOT = Path(__file__).resolve().parent.parent
_ALLOWED = {"infrastructure/bot_adapters.py"}


def _imports_bot(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "bot" or mod.startswith("bot."):
                return True
        elif isinstance(node, ast.Import) and any(a.name == "bot" or a.name.startswith("bot.") for a in node.names):
            return True
    return False


def test_only_bot_adapters_imports_from_bot() -> None:
    offenders = []
    for py in _ROOT.rglob("*.py"):
        rel = py.relative_to(_ROOT).as_posix()
        if rel.startswith("tests/") or rel in _ALLOWED:
            continue
        if _imports_bot(ast.parse(py.read_text())):
            offenders.append(rel)
    assert not offenders, f"guardian modules importing from bot/ outside bot_adapters: {offenders}"


def test_bot_adapters_exists_and_is_the_boundary() -> None:
    assert (_ROOT / "infrastructure" / "bot_adapters.py").exists()
    assert _imports_bot(ast.parse((_ROOT / "infrastructure" / "bot_adapters.py").read_text()))
