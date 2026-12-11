"""Architectural tests: the application layer must not import infrastructure or presentation code."""

from __future__ import annotations

import ast
from pathlib import Path


BOT_ROOT = Path(__file__).parent.parent.parent.parent
APPLICATION_ROOT = BOT_ROOT / "application"
# Guard against the vacuous-scan bug - see bot/tests/unit/domain/test_architecture.py.
assert APPLICATION_ROOT.is_dir(), f"APPLICATION_ROOT {APPLICATION_ROOT} missing - arch test would scan nothing"

ALLOWED_TOPLEVEL = {
    # stdlib
    "abc",
    "asyncio",
    "bisect",
    "collections",
    "contextlib",
    "copy",
    "dataclasses",
    "datetime",
    "decimal",
    "enum",
    "functools",
    "itertools",
    "logging",
    "math",
    "pathlib",
    "re",
    "types",
    "typing",
    "uuid",
    "warnings",
    # project-internal
    "bot",
    # shared/: cross-context published contracts (market-data schema, venues,
    # json contracts) - a shared kernel any context may depend on, not infra.
    "shared",
    # logging (structlog is a cross-cutting concern, not infrastructure)
    "structlog",
    # annotations
    "__future__",
}


def _collect_imports(path: Path) -> set[str]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imports.add(node.module.split(".")[0])
    return imports


def test_application_imports_only_allowed_packages():
    offenders: list[tuple[Path, set[str]]] = []
    for py_file in APPLICATION_ROOT.rglob("*.py"):
        imports = _collect_imports(py_file)
        bad = imports - ALLOWED_TOPLEVEL
        if bad:
            offenders.append((py_file, bad))
    if offenders:
        msg = ["application modules import disallowed names:"]
        for f, bad in offenders:
            msg.append(f"  {f.relative_to(BOT_ROOT)}: {sorted(bad)}")
        raise AssertionError("\n".join(msg))


def test_application_does_not_import_from_bot_infrastructure():
    for py_file in APPLICATION_ROOT.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("bot.infrastructure"):
                raise AssertionError(
                    f"{py_file} imports from bot.infrastructure - application must not depend on infrastructure"
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("bot.infrastructure"):
                        raise AssertionError(
                            f"{py_file} imports {alias.name} - application must not depend on infrastructure"
                        )


def test_application_does_not_import_from_bot_presentation():
    for py_file in APPLICATION_ROOT.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("bot.presentation"):
                raise AssertionError(
                    f"{py_file} imports from bot.presentation - application must not depend on presentation"
                )


def test_application_does_not_import_framework_libs():
    """Application must stay framework-agnostic (like domain)."""
    forbidden = {"sqlalchemy", "aiohttp", "ccxt", "dishka", "fastapi"}
    # Note: pydantic is TBD - allowed if we pick it for ports, otherwise here.
    for py_file in APPLICATION_ROOT.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in forbidden:
                    raise AssertionError(f"{py_file} imports from {node.module} - application must be framework-free")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in forbidden:
                        raise AssertionError(f"{py_file} imports {alias.name} - application must be framework-free")
