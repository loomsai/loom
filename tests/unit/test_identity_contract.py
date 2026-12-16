"""Every read that matches entity names reaches the alias map through one helper.

`server.memory.app.identity` resolves names into clusters with the decisions people
made. A module that names `entity_canonical_map` in a statement, or a name-matching
read that does not go through the helper, would answer with joins people separated or
names people hid.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"
HELPER = "server.memory.app.identity"

# The modules whose statements name the map: its store, the one-time pass's repair
# (which reads every stored join version), the erasure steps and census, the insights
# table list and the partition layout.
MAP_STATEMENTS = frozenset(
    {
        "server/memory/store/entity_identity.py",
        "server/memory/store/entity_repair.py",
        "server/erasure/app/saga_steps.py",
        "server/erasure/store/census.py",
        "server/erasure/store/stamped.py",
        "server/erasure/store/steps_memory.py",
        "server/insights/app/ops.py",
        "server/core/schema/partition_layout.py",
    }
)

# The name-matching reads, and the aggregate readers that sum names per cluster
# (`namespace.summary` and `memory.outline` through `graph_entities`): each resolves its
# names through the helper.
IMPORTERS = frozenset(
    {
        "server/memory/app/facts.py",
        "server/memory/app/curation.py",
        "server/memory/app/dedup.py",
        "server/memory/app/search/scope.py",
        "server/memory/app/search/computed.py",
        "server/memory/app/search/graph.py",
        "server/memory/app/graph_entities.py",
        "server/identity/app/namespace_catalog.py",
        "server/memory/app/entity_communities.py",
        "server/memory/app/entity_export.py",
        "server/memory/app/consolidate.py",
    }
)

# Replaced by the helper, and the write path's resolution helpers: writes store names as
# written.
GONE = frozenset(
    {
        "lookup_canonical_entities",
        "apply_entity_resolution",
        "resolved_entity_list",
        "resolve_projection_entity_map",
    }
)


@cache
def _modules() -> dict[str, ast.Module]:
    return {
        str(path.relative_to(ROOT)): ast.parse(path.read_text(), str(path))
        for path in sorted(SERVER.rglob("*.py"))
    }


def _strings(tree: ast.Module) -> list[str]:
    """The string constants of `tree` that are no docstring."""
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def _imports_helper(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name == HELPER for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (
            node.module == HELPER
            or (
                node.module == "server.memory.app" and any(a.name == "identity" for a in node.names)
            )
        ):
            return True
    return False


def _defined(tree: ast.Module) -> set[str]:
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    }


def test_only_the_identity_store_names_the_map_in_a_statement() -> None:
    naming = {
        path
        for path, tree in _modules().items()
        if any("entity_canonical_map" in s for s in _strings(tree))
    }
    assert naming - MAP_STATEMENTS == set()


def test_every_name_matching_read_resolves_through_the_helper() -> None:
    modules = _modules()
    missing = {path for path in IMPORTERS if not _imports_helper(modules[path])}
    assert missing == set()


def test_the_replaced_resolution_helpers_are_gone() -> None:
    defined = set().union(*(_defined(tree) for tree in _modules().values()))
    assert GONE & defined == set()
