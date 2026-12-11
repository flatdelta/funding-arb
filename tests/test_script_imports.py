"""Operator scripts must still import what they claim to import."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = _REPO_ROOT / "scripts"
_CONTEXTS = ("bot", "treasury", "api", "backtester", "shared", "data_daemon")

# Deliberately unguarded - see scripts/archive/README.md.
_ARCHIVE = _SCRIPTS / "archive"


def _script_files() -> list[Path]:
    return sorted(p for p in _SCRIPTS.rglob("*.py") if _ARCHIVE not in p.parents)


def _cross_context_imports(path: Path) -> list[tuple[str, str]]:
    """(module, symbol) pairs this script imports from our own contexts."""
    try:
        tree = ast.parse(path.read_text())
    except SyntaxError as exc:  # pragma: no cover - a syntax error fails the test below
        pytest.fail(f"{path.relative_to(_REPO_ROOT)} does not parse: {exc}")
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] in _CONTEXTS:
            found.extend((node.module, alias.name) for alias in node.names if alias.name != "*")
    return found


def test_every_cross_context_import_in_scripts_resolves() -> None:
    broken: list[str] = []
    for script in _script_files():
        for module, symbol in _cross_context_imports(script):
            try:
                mod = importlib.import_module(module)
            except Exception as exc:
                broken.append(f"{script.relative_to(_REPO_ROOT)}: {module} -> {type(exc).__name__}: {exc}")
                continue
            if not hasattr(mod, symbol):
                broken.append(f"{script.relative_to(_REPO_ROOT)}: {module}.{symbol} no longer exists")
    assert not broken, "operator scripts broken by a rename:\n  " + "\n  ".join(broken)


def test_scripts_do_not_import_private_names_across_contexts() -> None:
    # An underscore is the author saying "this may change without notice".
    offenders = [
        f"{script.relative_to(_REPO_ROOT)}: {module}.{symbol}"
        for script in _script_files()
        for module, symbol in _cross_context_imports(script)
        if symbol.startswith("_")
    ]
    assert not offenders, "private cross-context imports (make the helper public instead):\n  " + "\n  ".join(
        offenders
    )
