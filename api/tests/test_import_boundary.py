"""Import boundary for api view modules."""

from __future__ import annotations

import ast
from pathlib import Path


_API_ROOT = Path(__file__).resolve().parents[1]

_FEATURES = {"trading_view", "treasury_view", "system_view", "funding_view", "capital_view"}
_PLATFORM = "api_platform"


def _api_package(module: str) -> str | None:
    parts = module.split(".")
    if len(parts) >= 2 and parts[0] == "api":
        return parts[1]
    return None


def _imported_api_packages(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    packages: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                pkg = _api_package(alias.name)
                if pkg is not None:
                    packages.add(pkg)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            pkg = _api_package(node.module)
            if pkg is not None:
                packages.add(pkg)
    return packages


def _module_files(package: str) -> list[Path]:
    return sorted((_API_ROOT / package).rglob("*.py"))


def test_feature_modules_import_only_themselves_and_the_platform() -> None:
    violations: list[str] = []
    for feature in sorted(_FEATURES):
        allowed = {feature, _PLATFORM}
        for path in _module_files(feature):
            illegal = _imported_api_packages(path) - allowed
            if illegal:
                rel = path.relative_to(_API_ROOT.parent)
                violations.append(f"{rel}: imports {sorted(illegal)}")
    assert not violations, (
        "feature modules must not import each other - platform-worthy code "
        "belongs in api_platform:\n" + "\n".join(violations)
    )


def test_platform_imports_no_feature_module() -> None:
    violations: list[str] = []
    for path in _module_files(_PLATFORM):
        illegal = _imported_api_packages(path) & _FEATURES
        if illegal:
            rel = path.relative_to(_API_ROOT.parent)
            violations.append(f"{rel}: imports {sorted(illegal)}")
    assert not violations, "api_platform sits below the features and must not know them:\n" + "\n".join(violations)


def test_the_feature_list_is_current() -> None:
    """A new view package must join _FEATURES - otherwise the boundary silently stops covering it."""
    actual = {
        p.name
        for p in _API_ROOT.iterdir()
        if (p / "__init__.py").exists() and not (p / "__main__.py").exists() and p.name != "tests"
    }
    assert actual == _FEATURES | {_PLATFORM}
