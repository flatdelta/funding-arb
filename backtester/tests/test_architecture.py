"""Architecture invariants for the backtester."""

from __future__ import annotations

import ast
from pathlib import Path


_PKG_ROOT = Path(__file__).resolve().parent.parent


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


class TestEngineUsesPortsOnly:
    """`backtester/engine/` may not import `bot.infrastructure.*`."""

    def test_no_bot_infrastructure_imports_in_engine(self) -> None:
        engine_dir = _PKG_ROOT / "engine"
        offenders: list[tuple[str, list[str]]] = []
        for py in _py_files(engine_dir):
            infra_imports = [
                i
                for i in _imports_in(py)
                if i.startswith("bot.infrastructure") and not i.startswith("bot.infrastructure.exchanges.profiles")
            ]
            if infra_imports:
                offenders.append((py.name, infra_imports))
        assert not offenders, (
            f"engine modules must depend on bot.application.ports, not bot.infrastructure: {offenders}"
        )


class TestMakerExecutorImports:
    """M5 BacktestExecutor must import the shared policy directly, without pulling in any live-side
    infrastructure.
    """

    def test_maker_executor_uses_policy_and_profile_only(self) -> None:
        path = _PKG_ROOT / "engine" / "maker_executor.py"
        imports = _imports_in(path)
        # Must import the policy module by name.
        assert any(i == "bot.application.services.maker_execution_policy" for i in imports), (
            f"maker_executor must import the maker policy: {imports}"
        )
        # Must not import any bot.infrastructure module other than the profile
        # registry exemption.
        infra = [
            i
            for i in imports
            if i.startswith("bot.infrastructure") and not i.startswith("bot.infrastructure.exchanges.profiles")
        ]
        assert not infra, f"maker_executor must not import bot.infrastructure (except profiles registry): {infra}"


class TestDataLayerUsesSharedOnly:
    """`backtester/data/` is pure data classes; no wiring imports allowed."""

    def test_no_bot_infrastructure_imports_in_data(self) -> None:
        data_dir = _PKG_ROOT / "data"
        offenders: list[tuple[str, list[str]]] = []
        for py in _py_files(data_dir):
            infra_imports = [
                i
                for i in _imports_in(py)
                if i.startswith("bot.infrastructure") and not i.startswith("bot.infrastructure.exchanges.profiles")
            ]
            if infra_imports:
                offenders.append((py.name, infra_imports))
        assert not offenders, f"data layer must not import bot.infrastructure: {offenders}"


class TestEntryPointUsesDIComposition:
    """`backtester/__main__.py` and `backtester/sweep/` go through di/, not direct concrete imports
    from `bot.infrastructure.*`.
    """

    def test_no_bot_infrastructure_imports_in_main(self) -> None:
        main_path = _PKG_ROOT / "__main__.py"
        infra_imports = [i for i in _imports_in(main_path) if i.startswith("bot.infrastructure")]
        assert not infra_imports, f"__main__ must not import bot.infrastructure: {infra_imports}"

    def test_no_bot_infrastructure_imports_in_sweep(self) -> None:
        sweep_dir = _PKG_ROOT / "sweep"
        offenders: list[tuple[str, list[str]]] = []
        for py in _py_files(sweep_dir):
            infra_imports = [
                i
                for i in _imports_in(py)
                if i.startswith("bot.infrastructure") and not i.startswith("bot.infrastructure.exchanges.profiles")
            ]
            if infra_imports:
                offenders.append((py.name, infra_imports))
        assert not offenders, f"sweep modules must not import bot.infrastructure: {offenders}"
