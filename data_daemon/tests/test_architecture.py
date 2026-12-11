"""Verify that the dependency rule is respected:
domain -> (nothing external)
application -> domain only
infrastructure -> domain, application
"""

from __future__ import annotations

import ast
from pathlib import Path


_PKG_ROOT = Path(__file__).resolve().parent.parent


def _expand_imports(module_path: Path) -> list[str]:
    """Get fully qualified imports from a Python file."""
    source = module_path.read_text()
    tree = ast.parse(source)
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    return imports


def _collect_py_files(directory: Path) -> list[Path]:
    return [p for p in directory.rglob("*.py") if p.name != "__init__.py"]


class TestDomainIndependence:
    """Domain layer must not import from application or infrastructure."""

    def test_domain_does_not_import_infra(self) -> None:
        domain_dir = _PKG_ROOT / "domain"
        for py in _collect_py_files(domain_dir):
            full_imports = _expand_imports(py)
            assert "data_daemon.infrastructure" not in full_imports, f"{py.name} imports from infrastructure"
            assert "data_daemon.application" not in full_imports, f"{py.name} imports from application"


class TestApplicationLayer:
    """Application layer may import domain but not infrastructure."""

    def test_application_does_not_import_infra(self) -> None:
        app_dir = _PKG_ROOT / "application"
        for py in _collect_py_files(app_dir):
            full_imports = _expand_imports(py)
            infra_imports = [i for i in full_imports if ".infrastructure." in i]
            assert not infra_imports, f"{py.name} imports from infrastructure: {infra_imports}"


class TestApplicationIsFrameworkFree:
    """Application orchestrates domain through ports - it must not reach for the dataframe/parquet
    stack itself.
    """

    # The parquet/dataframe IO stack - these belong behind an infrastructure
    # port, never in an application handler.
    _BLACKLIST = ("polars", "pyarrow", "pandas", "duckdb")

    def test_application_does_not_import_dataframe_frameworks(self) -> None:
        app_dir = _PKG_ROOT / "application"
        offenders: list[tuple[str, list[str]]] = []
        for py in _collect_py_files(app_dir):
            bad = [i for i in _expand_imports(py) if i.split(".")[0] in self._BLACKLIST]
            if bad:
                offenders.append((py.name, bad))
        assert not offenders, (
            f"application must route parquet/dataframe IO through an infrastructure port, "
            f"not import it directly: {offenders}"
        )
