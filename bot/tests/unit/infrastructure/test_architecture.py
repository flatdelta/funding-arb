"""Architecture tests for bot/infrastructure."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path


# Path(__file__) = .../bot/tests/unit/infrastructure/test_architecture.py
# parent x4          = .../bot/
BOT_ROOT = Path(__file__).parent.parent.parent.parent
INFRA_ROOT = BOT_ROOT / "infrastructure"

_PROFILE_BOUND_FILES = (
    INFRA_ROOT / "exchanges" / "ccxt_factory.py",
    INFRA_ROOT / "exchanges" / "ccxt_translation.py",
    INFRA_ROOT / "exchanges" / "ccxt_live_gateway.py",
    INFRA_ROOT / "market_data" / "parquet_rate_repository.py",
)


def test_infrastructure_does_not_import_presentation() -> None:
    for py_file in INFRA_ROOT.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in _walk_runtime(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("bot.presentation"):
                raise AssertionError(f"{py_file.relative_to(BOT_ROOT)} imports bot.presentation")


def test_infrastructure_does_not_import_use_cases() -> None:
    for py_file in INFRA_ROOT.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in _walk_runtime(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("bot.application.use_cases")
            ):
                raise AssertionError(f"{py_file.relative_to(BOT_ROOT)} imports bot.application.use_cases")


def test_profile_bound_files_do_not_branch_on_venue_string() -> None:
    """Fail if any profile-bound file compares a venue identifier to a string literal."""
    violations: list[str] = []
    for path in _PROFILE_BOUND_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            for left, right in _compare_pairs(node):
                if _is_venue_id_vs_literal(left, right):
                    line = getattr(node, "lineno", "?")
                    violations.append(f"{path.relative_to(BOT_ROOT)}:{line}")
    if violations:
        raise AssertionError(
            "venue-string branching found in a profile-bound file - "
            "move per-venue behaviour onto ExchangeProfile "
            "(see profile.py methods + profiles/* overrides):\n  " + "\n  ".join(violations)
        )


# Helpers


def _walk_runtime(tree: ast.AST) -> Iterator[ast.AST]:
    """Walk every node EXCEPT bodies of `if TYPE_CHECKING:` blocks."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.If) and _is_type_checking_block(node):
            # Walk the orelse (else branch) since it executes at runtime, but
            # skip the body (the type-only branch).
            for or_node in node.orelse:
                yield from _walk_runtime(or_node)
            continue
        yield node
        yield from _walk_runtime(node)


def _is_type_checking_block(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _compare_pairs(node: ast.Compare) -> Iterator[tuple[ast.AST, ast.AST]]:
    """Yield (left, right) pairs for every comparator in `node`."""
    yield node.left, node.comparators[0]
    yield from zip(node.comparators, node.comparators[1:], strict=False)


def _is_venue_id_vs_literal(a: ast.AST, b: ast.AST) -> bool:
    """True when one side is a venue identifier (an attribute chain ending in `.name` or a bare
    ``exchange`` Name) and the other side is a string `Constant`.
    """
    side_a = _is_venue_identifier(a) and _is_string_constant(b)
    side_b = _is_string_constant(a) and _is_venue_identifier(b)
    return side_a or side_b


def _is_string_constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _is_venue_identifier(node: ast.AST) -> bool:
    return _ends_with_dot_name(node) or _is_exchange_name(node)


def _is_exchange_name(node: ast.AST) -> bool:
    """Bare `exchange` identifier - the parameter shape used by
    `parquet_rate_repository._normalize(exchange: str, ...)`.
    """
    return isinstance(node, ast.Name) and node.id == "exchange"


def _ends_with_dot_name(node: ast.AST) -> bool:
    """Detect attribute chains whose terminal segment is `.name`, optionally followed by `.lower()` /
    `.upper()` / `.casefold()`.
    """
    target = node
    # Strip a single trailing case-folding call if present.
    if (
        isinstance(target, ast.Call)
        and isinstance(target.func, ast.Attribute)
        and target.func.attr in {"lower", "upper", "casefold"}
        and not target.args
        and not target.keywords
    ):
        target = target.func.value
    return isinstance(target, ast.Attribute) and target.attr == "name"
