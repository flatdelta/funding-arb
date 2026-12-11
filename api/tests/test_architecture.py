"""Architecture invariants for the api read-model contexts."""

from __future__ import annotations

import ast
from pathlib import Path


_API_ROOT = Path(__file__).resolve().parent.parent
_CONTEXTS = ("trading_view", "system_view", "funding_view", "api_platform")

# The composition root - the one application module allowed to import infra.
_COMPOSITION_ROOTS = {"di.py"}

_FRAMEWORKS = ("sqlalchemy", "polars", "pyarrow", "fastapi", "dishka", "pydantic", "psycopg")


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


def _is_api_infra_import(module: str) -> bool:
    parts = module.split(".")
    return len(parts) >= 3 and parts[0] == "api" and parts[2] == "infrastructure"


def test_api_roots_exist() -> None:
    for ctx in ("trading_view", "system_view", "funding_view"):
        app = _API_ROOT / ctx / "application"
        assert app.is_dir(), f"{ctx} application dir missing: {app}"
        assert _py_files(app), f"{ctx} application has no modules to check"


def test_application_does_not_import_infrastructure() -> None:
    """Interactors/ports depend on ports, never on api.*.infrastructure - only each context's di.py
    composition root may wire concrete readers.
    """
    offenders: list[tuple[str, list[str]]] = []
    for ctx in _CONTEXTS:
        app_dir = _API_ROOT / ctx / "application"
        if not app_dir.is_dir():
            continue
        for py in _py_files(app_dir):
            if py.name in _COMPOSITION_ROOTS:
                continue
            infra = [i for i in _imports_in(py) if _is_api_infra_import(i)]
            if infra:
                offenders.append((f"{ctx}/application/{py.name}", infra))
    assert not offenders, (
        f"api application must depend on application.ports, not api.*.infrastructure "
        f"(only di.py may wire infra): {offenders}"
    )


def test_domain_is_pure() -> None:
    """Read-DTO domains import neither sibling layers nor frameworks."""
    offenders: list[tuple[str, list[str]]] = []
    checked = 0
    for ctx in _CONTEXTS:
        domain_dir = _API_ROOT / ctx / "domain"
        if not domain_dir.is_dir():
            continue
        for py in _py_files(domain_dir):
            checked += 1
            bad = [
                i
                for i in _imports_in(py)
                if (i.startswith("api.") and (".infrastructure" in i or ".application" in i))
                or i.split(".")[0] in _FRAMEWORKS
            ]
            if bad:
                offenders.append((f"{ctx}/domain/{py.name}", bad))
    assert checked, "no api domain modules found to check"
    assert not offenders, f"api domain must stay pure (no app/infra/framework imports): {offenders}"
