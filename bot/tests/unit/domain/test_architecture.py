"""Architectural tests: the domain layer must not import from outside stdlib or from other bot/*
layers.
"""

from __future__ import annotations

import ast
from pathlib import Path


BOT_ROOT = Path(__file__).parent.parent.parent.parent
DOMAIN_ROOT = BOT_ROOT / "domain"
assert DOMAIN_ROOT.is_dir(), f"DOMAIN_ROOT {DOMAIN_ROOT} missing - arch test would scan nothing"

# Modules from stdlib / Python builtins that are always OK.
ALLOWED_TOPLEVEL = {
    # stdlib
    "abc",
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
    "math",
    "pathlib",
    "re",
    "typing",
    "uuid",
    "warnings",
    # project-internal
    "bot",
    # Ambient libs that are not infrastructure/framework coupling, so they do not
    # threaten domain purity. numpy: vectorized rate-series math in rate_persistence
    # (the 44x Phase-1 speedup) - a pure compute lib, no I/O. structlog:
    # cross-cutting logging (also allowed in the application layer).
    "numpy",
    "structlog",
    # Pure cross-context contract leaves under shared/ (stdlib-only: venues,
    # funding_math, exchange_categories).
    "shared",
    # for __future__ annotations
    "__future__",
}

# shared/ modules the domain must not import - they pull infra deps (pyarrow,
# opentelemetry) that would breach domain purity.
_IMPURE_SHARED_MODULES = (
    "shared.market_data_schema",
    "shared.logging",
    "shared.json_contracts",
)


def _collect_imports_from_file(path: Path) -> set[str]:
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


def test_domain_imports_only_stdlib_or_bot_domain():
    """Walk every .py file under bot/domain and assert the import whitelist."""
    offenders: list[tuple[Path, set[str]]] = []
    for py_file in DOMAIN_ROOT.rglob("*.py"):
        imports = _collect_imports_from_file(py_file)
        bad = imports - ALLOWED_TOPLEVEL
        if bad:
            offenders.append((py_file, bad))

    if offenders:
        msg_lines = ["domain modules import disallowed names:"]
        for f, bad in offenders:
            msg_lines.append(f"  {f.relative_to(BOT_ROOT)}: {sorted(bad)}")
        raise AssertionError("\n".join(msg_lines))


def test_domain_does_not_import_from_bot_application():
    """Explicit double-check: no domain file actually imports bot.application."""
    for py_file in DOMAIN_ROOT.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("bot.application"):
                raise AssertionError(f"{py_file} imports from bot.application - domain must be independent")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("bot.application"):
                        raise AssertionError(f"{py_file} imports {alias.name} - domain must be independent")


def test_domain_does_not_import_from_bot_infrastructure():
    for py_file in DOMAIN_ROOT.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("bot.infrastructure"):
                raise AssertionError(f"{py_file} imports from bot.infrastructure - domain must be independent")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("bot.infrastructure"):
                        raise AssertionError(f"{py_file} imports {alias.name} - domain must be independent")


def test_domain_does_not_import_impure_shared():
    """The domain may import pure ``shared`` leaves (venues, funding_math) but never the infra-bearing
    ones (market_data_schema -> pyarrow, logging -> otel), which would smuggle a framework into the
    domain through the ``shared`` allow.
    """
    for py_file in DOMAIN_ROOT.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            mods: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module:
                mods.append(node.module)
            elif isinstance(node, ast.Import):
                mods.extend(alias.name for alias in node.names)
            for mod in mods:
                if mod.startswith(_IMPURE_SHARED_MODULES):
                    raise AssertionError(f"{py_file} imports {mod} - domain must not pull infra via shared")


def test_domain_does_not_import_framework_libs():
    """Quick check for common framework imports that shouldn't appear."""
    forbidden = {"sqlalchemy", "pydantic", "aiohttp", "ccxt", "dishka", "fastapi"}
    for py_file in DOMAIN_ROOT.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            top = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in forbidden:
                        raise AssertionError(f"{py_file} imports {alias.name} - domain must be framework-free")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in forbidden:
                    raise AssertionError(f"{py_file} imports from {node.module} - domain must be framework-free")
