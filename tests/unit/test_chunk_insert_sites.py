"""Every statement under server/ that makes a chunk of `loom.chunks` live is listed
with the reason its index row is written first, and is reached only through
`server/knowledge/app/chunk_writes.py`.

A defect this fails on: a new insert into `loom.chunks`, or a second caller of one of
the listed statements, that writes a chunk to a namespace whose method is `hnsw` with
no row in `loom.chunk_vectors`: a live chunk no index search can find. A delete of
supersession rows that makes no chunk live is listed with its one caller too.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WRITES = "server/knowledge/app/chunk_writes.py"

# (file, function) of each statement, and why no chunk it makes live lacks an index row.
SITES: dict[tuple[str, str], str] = {
    ("server/knowledge/store/chunks.py", "insert_chunks"): (
        "the batch insert of knowledge.add, knowledge.upsert, knowledge.bulk_add and an "
        "ingest's publish: chunk_writes.insert_chunks inserts the batch's index rows first"
    ),
    ("server/knowledge/store/chunks.py", "copy_revision"): (
        "a move's copy into another namespace: chunk_writes.copy_revision copies the same "
        "rows into the index first, with one INSERT ... SELECT"
    ),
    ("server/knowledge/store/chunks.py", "copy_revisions"): (
        "a tag rewrite's copy of many documents to their new versions in the namespace: "
        "chunk_writes.copy_revisions copies the same rows into the index first, inside "
        "ClickHouse"
    ),
    ("server/knowledge/store/restore.py", "unretire"): (
        "no insert: a restore deletes the supersession rows of retired ingestions, which "
        "makes their chunks live; chunk_writes.unretire fills their index rows first"
    ),
    ("server/knowledge/store/retired_purge.py", "delete_supersessions"): (
        "no insert, and no chunk made live: the purge deletes the supersession rows of "
        "versions whose chunk rows its statement before deleted, so no index row is owed"
    ),
    ("server/knowledge/store/document_purge.py", "_purge_slice"): (
        "no insert, and no chunk made live: a removed document's purge deletes the "
        "supersession rows of versions whose chunk rows the step before deleted"
    ),
}
# The one caller of each listed function.
CALLERS = {name: WRITES for _, name in SITES} | {
    "delete_supersessions": "server/knowledge/workers/retired_purge.py",
    "_purge_slice": "server/knowledge/store/document_purge.py",
}

_INSERT = re.compile(r"\bINSERT\s+INTO\s+loom\.chunks\b")
_UNRETIRE = re.compile(r"\bDELETE\s+FROM\s+(?:loom\.chunk_supersessions|\{SUPERSESSIONS_TABLE\})")


def _text(node: ast.AST) -> str:
    """A string literal's text, an f-string's with each expression as `{source}`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(part.value)
            if isinstance(part, ast.Constant)
            else "{" + ast.unparse(part.value) + "}"  # type: ignore[attr-defined]
            for part in node.values
        )
    return ""


def _writes_chunks(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "insert" and node.args:
            return _text(node.args[0]) == "loom.chunks"
        return False
    text = _text(node)
    return bool(_INSERT.search(text) or _UNRETIRE.search(text))


def _sites(path: Path) -> set[tuple[str, str]]:
    """The functions of `path` that hold a statement which makes a chunk live; a
    statement at module level is reported under ''."""
    tree = ast.parse(path.read_text())
    rel = str(path.relative_to(ROOT))
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if _writes_chunks(node):
            found.add((rel, function))
        if isinstance(node, ast.JoinedStr):
            return  # its parts are fragments of the one statement
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "")
    return found


def test_every_insert_into_loom_chunks_is_listed() -> None:
    found: set[tuple[str, str]] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        found |= _sites(path)
    assert found == set(SITES)
    assert all(reason for reason in SITES.values())


def test_each_listed_statement_has_one_caller() -> None:
    """No second path reaches a listed statement: a call of it anywhere but
    `chunk_writes.py` would write a chunk with no index row."""
    callers: dict[str, set[str]] = {name: set() for name in CALLERS}
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name not in callers:
                continue
            # `chunk_writes.<name>(...)` is the wrapper, not the statement.
            if isinstance(func, ast.Attribute) and ast.unparse(func.value) == "chunk_writes":
                continue
            callers[name].add(rel)
    assert callers == {name: {only} for name, only in CALLERS.items()}
