"""Every statement under server/ that deletes or mutates rows of `loom.memory_embeddings`
is listed in one class, each of which removes the rows' vector copies from
`loom.memory_vectors` or needs no change there.

A defect this fails on: a new delete of search documents whose vectors stay in the
index with no drop or purge request to remove them, and a tombstone that changes more
than `tombstoned_at`, which keeps the row's version but changes what it holds.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

from server.erasure.app import saga_steps
from server.erasure.store import mutations, reclaim
from server.insights.domain.provider_rebuild import REBUILD_TABLES
from server.insights.store import provider_index
from server.memory.store import decision_purge, lifecycle, redaction, refusals
from server.storage import retention_overrides

ROOT = Path(__file__).resolve().parents[2]

# A step of a saga that runs `memory_vectors.drop` after it: (file, function) -> step.
SAGA = {
    # `memory.retire` runs it again after the drop, for a row written since, whose index
    # copy the census counts.
    ("server/erasure/store/steps_memory.py", "delete_embeddings_by_user"): (
        "memory_embeddings.tombstone"
    ),
    # `memory_embeddings.tombstone` runs it first, `shared.tombstone` before the copies.
    ("server/erasure/store/steps_memory.py", "delete_shared_embeddings_by_user"): (
        "shared.tombstone"
    ),
    ("server/erasure/store/steps_memory.py", "delete_embeddings_by_namespace"): (
        "memory_embeddings.tombstone"
    ),
    # `memory.retire` runs it again after the drop, and finds only what this step retired.
    ("server/erasure/store/steps_graph.py", "delete_summary_embeddings_by_user"): (
        "consolidated.tombstone"
    ),
}
# A delete followed by a purge request: (file, function holding the statement) -> the
# function that sends it and the request.
PURGED = {
    ("server/memory/store/redaction.py", "<module>"): redaction.run_scrubs,
    ("server/memory/store/refusals.py", "_delete_old_vector"): refusals._delete_old_vector,
    # windowed (`request_purge_within`) or at the next audit (`request_purge`), by `vectors`
    (
        "server/memory/store/decision_purge.py",
        "delete_embeddings",
    ): decision_purge.delete_embeddings,
}
# `ALTER TABLE ... UPDATE tombstoned_at`: the version and the vector stay, so the index
# copy holds nothing its source does not, and the audit counts it dead.
TOMBSTONES = {("server/memory/store/lifecycle.py", "_clear_clickhouse_scope")}

_HELPERS = {"tombstone_scoped", "delete_scoped", "count_then_mutate", "_tombstone_where"}
_MUTATION = re.compile(
    r"\b(DELETE\s+FROM|ALTER\s+TABLE|TRUNCATE|DROP\s+TABLE|EXCHANGE|RENAME)\b[^;]*"
    r"\bloom\.memory_embeddings\b"
)


def _text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(p.value) for p in node.values if isinstance(p, ast.Constant))
    return ""


def _sites(path: Path, root: Path) -> set[tuple[str, str]]:
    rel = str(path.relative_to(root))
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return  # a docstring
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in _HELPERS and node.args and _text(node.args[0]) == "loom.memory_embeddings":
                found.add((rel, function))
        if _MUTATION.search(_text(node)):
            found.add((rel, function))
        if isinstance(node, ast.JoinedStr):
            return
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(path.read_text()), "<module>")
    return found


def _every_site(root: Path = ROOT) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted((root / "server").rglob("*.py")):
        found |= _sites(path, root)
    return found


def test_every_delete_of_search_documents_is_classified() -> None:
    assert _every_site() == set(SAGA) | set(PURGED) | TOMBSTONES


def test_each_saga_step_comes_before_its_sagas_drop() -> None:
    for saga in (saga_steps.USER_STEPS, saga_steps.NAMESPACE_STEPS):
        order = [name for name, _ in saga]
        drop = order.index("memory_vectors.drop")
        for step in set(SAGA.values()) & set(order):
            assert order.index(step) < drop, step


def test_each_purge_site_requests_the_purge_after_its_delete() -> None:
    for function in PURGED.values():
        source = inspect.getsource(function)
        request = re.search(r"request_purge(_within)?\(", source)
        assert request is not None
        assert source.index("execute(") < request.start()


def test_the_tombstones_set_only_tombstoned_at() -> None:
    for function in (lifecycle._tombstone_where, mutations.tombstone_scoped):
        updates = re.findall(r"UPDATE\s+([^\n\"]*)", inspect.getsource(function))
        assert updates and all(u.startswith("tombstoned_at = {") for u in updates), updates
        assert all("," not in u for u in updates), updates


def test_the_table_generic_removals_reach_the_index_too() -> None:
    """The retention TTL has a twin on the index table, reclaim rewrites only rows
    already deleted, and a provider rebuild that replaces the table resets every
    index."""
    tables = {t.table for t in retention_overrides.TARGETS}
    assert {"loom.memory_embeddings", "loom.memory_vectors"} <= tables
    assert "APPLY DELETED MASK" in inspect.getsource(reclaim.apply_deleted_mask)
    assert "memory_embeddings" in REBUILD_TABLES
    assert "INDEX_SPECS" in inspect.getsource(provider_index.reset_derived_index)


def test_a_planted_delete_fails_the_scan(tmp_path: Path) -> None:
    (tmp_path / "server").mkdir()
    (tmp_path / "server" / "planted.py").write_text(
        "async def sneak(ch):\n"
        "    await ch.execute('DELETE FROM loom.memory_embeddings WHERE org = {org:String}')\n"
    )
    assert _every_site(tmp_path) == {("server/planted.py", "sneak")}
