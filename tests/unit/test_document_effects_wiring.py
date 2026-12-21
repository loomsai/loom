"""Every function under `server/` that publishes a document row through the documents
store (`insert_one`, `insert_many`) runs the write's effects (`document_effects`), or is
listed here: a helper whose effects another function of its module runs once the
helper's row is in, or a function that runs none, with the reason. A new write route
cannot forget its effects.

Reads syntax trees only; no import of a handler."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_STORE = "server.knowledge.store.documents"
_INSERTS = frozenset({"insert_one", "insert_many"})
_EFFECTS = frozenset({"after_publish", "after_publish_many", "after_delete", "after_delete_many"})

# "<path>:<function>" -> the function of the same module that runs its effects.
EFFECTS_IN_CALLER = {
    "server/knowledge/app/writes.py:_store_text": "commit_text",
    "server/knowledge/app/writes.py:_carry_and_edit": "_edit_under_claim",
    "server/knowledge/app/writes.py:_store_edit": "_edit_under_claim",
    "server/knowledge/app/writes.py:_commit_bulk_rows": "_store_bulk_under_claim",
    "server/knowledge/app/ingest_run.py:_insert_document": "_row_effects",
    # The copy and the source's tombstone: their effects run once the move stands.
    "server/knowledge/app/move.py:_copy": "_delete_and_record",
    "server/knowledge/app/move.py:_delete_source": "_delete_and_record",
}

# "<path>:<function>" -> why it runs no effects.
NO_EFFECTS = {
    "server/knowledge/app/restore.py:_undo": (
        "takes back a restore that did not stand, whose effects never ran"
    ),
}


@dataclass
class _Function:
    inserts: bool = False
    effects: bool = False


def _store_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """The names the module gives the documents store, and its insert functions imported
    by name."""
    modules: set[str] = set()
    functions: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "server.knowledge.store":
            modules |= {a.asname or a.name for a in node.names if a.name == "documents"}
        elif isinstance(node, ast.ImportFrom) and node.module == _STORE:
            functions |= {a.asname or a.name for a in node.names if a.name in _INSERTS}
        elif isinstance(node, ast.Import):
            modules |= {a.asname for a in node.names if a.name == _STORE and a.asname}
    return modules, functions


def _functions(tree: ast.Module) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef]:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield node


def _called(call: ast.Call) -> tuple[str, str]:
    """(owner, name) of a call: ('documents_repo', 'insert_one'), ('', '_copy')."""
    func = call.func
    if isinstance(func, ast.Attribute):
        owner = func.value.id if isinstance(func.value, ast.Name) else ""
        return owner, func.attr
    return ("", func.id) if isinstance(func, ast.Name) else ("", "")


def _scan(path: Path) -> dict[str, _Function]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules, functions = _store_names(tree)
    found: dict[str, _Function] = {}
    for fn in _functions(tree):
        f = found.setdefault(fn.name, _Function())
        for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
            owner, name = _called(call)
            f.inserts |= (owner in modules and name in _INSERTS) or (
                not owner and name in functions
            )
            f.effects |= name in _EFFECTS
    return found


@cache
def _modules() -> dict[str, dict[str, _Function]]:
    """The functions of each module that names an insert function."""
    out = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel == "server/knowledge/store/documents.py":  # the store's own funnel
            continue
        if any(name in path.read_text(encoding="utf-8") for name in _INSERTS):
            out[rel] = _scan(path)
    return out


def test_every_document_insert_runs_its_effects() -> None:
    modules = _modules()
    missing = []
    for rel, functions in modules.items():
        for name, f in functions.items():
            key = f"{rel}:{name}"
            if not f.inserts or f.effects or key in NO_EFFECTS:
                continue
            runner = functions.get(EFFECTS_IN_CALLER.get(key, ""))
            if runner is None or not runner.effects:
                missing.append(key)
    assert not missing, (
        f"{missing}: call document_effects.after_publish (or after_delete) inside the claim, "
        "once the row is in, or list the function in EFFECTS_IN_CALLER or NO_EFFECTS"
    )


def test_every_listed_function_inserts_a_document() -> None:
    modules = _modules()
    stale = []
    for key in [*EFFECTS_IN_CALLER, *NO_EFFECTS]:
        rel, name = key.split(":")
        f = modules.get(rel, {}).get(name)
        if f is None or not f.inserts:
            stale.append(key)
    assert not stale, f"{stale}: listed, but inserts no document row; take it off the list"
