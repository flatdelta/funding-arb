"""Layer invariants for the guardian bounded context (the treasury's guard, reused)."""

from __future__ import annotations

import ast
from pathlib import Path


_PKG_ROOT = Path(__file__).resolve().parent.parent
_DOMAIN = _PKG_ROOT / "domain"
_APPLICATION = _PKG_ROOT / "application"

_FRAMEWORKS = (
    "sqlalchemy",
    "opentelemetry",
    "ccxt",
    "alembic",
    "polars",
    "pyarrow",
    "fastapi",
    "httpx",
    "psycopg",
    "structlog",
    "click",
)


def _imports_in(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.append(node.module)
    return out


def _py_files(directory: Path) -> list[Path]:
    return [p for p in directory.rglob("*.py") if p.name != "__init__.py"]


def test_layer_roots_exist() -> None:
    assert _py_files(_DOMAIN), "no domain modules found to check"
    assert _py_files(_APPLICATION), "no application modules found to check"


def test_domain_is_pure() -> None:
    offenders = []
    for py in _py_files(_DOMAIN):
        bad = [
            i
            for i in _imports_in(py)
            if i.startswith(("guardian.application", "guardian.infrastructure", "bot", "shared", "treasury"))
            or i.split(".")[0] in _FRAMEWORKS
        ]
        if bad:
            offenders.append((py.name, bad))
    assert not offenders, f"guardian domain must stay pure: {offenders}"


def test_application_does_not_import_infrastructure() -> None:
    offenders = []
    for py in _py_files(_APPLICATION):
        infra = [i for i in _imports_in(py) if i.startswith(("guardian.infrastructure", "bot"))]
        if infra:
            offenders.append((py.name, infra))
    assert not offenders, f"guardian application must depend on ports, not adapters: {offenders}"
