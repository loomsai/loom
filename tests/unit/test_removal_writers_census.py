"""Every removal record names how its removal was decided: each call of a record writer
passes `decided`, and a source's documents are retired only through `retire_page`, which
records the page before its deletes."""

from __future__ import annotations

import ast
import functools

from server.core.paths import REPO_ROOT

# The functions that write a removal record, each taking `decided`; `_new_row` is
# matched in its own module alone, where every new record is built.
WRITERS = frozenset({"privacy_remove", "defer_restorable", "record_candidates", "record_retiring"})
REMOVALS = "server/knowledge/app/document_removals.py"
# The names server code imports the sync module under.
SYNC_NAMES = frozenset({"sync", "source_sync"})


@functools.cache
def _calls() -> list[tuple[str, str, ast.Call]]:
    """Each call in server/, with its file and the function that makes it, of each file
    that names a writer or `retire` at all (read once)."""
    found: list[tuple[str, str, ast.Call]] = []
    words = (*WRITERS, "_new_row", "retire(")
    for path in sorted((REPO_ROOT / "server").rglob("*.py")):
        rel = str(path.relative_to(REPO_ROOT))
        text = path.read_text()
        if not any(word in text for word in words):
            continue
        tree = ast.parse(text)
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found += [(rel, fn.name, c) for c in ast.walk(fn) if isinstance(c, ast.Call)]
    return found


def _name(call: ast.Call) -> str:
    return getattr(call.func, "id", getattr(call.func, "attr", ""))


def _writes(rel: str, call: ast.Call) -> bool:
    return _name(call) in WRITERS or (rel == REMOVALS and _name(call) == "_new_row")


def test_every_record_writer_call_names_how_it_was_decided() -> None:
    missing = sorted(
        (rel, fn, _name(call))
        for rel, fn, call in _calls()
        if _writes(rel, call) and not any(k.arg == "decided" for k in call.keywords)
    )
    assert missing == [], "pass decided= to each removal record writer"


def test_a_source_document_is_retired_only_through_a_recorded_page() -> None:
    sync_file = "server/knowledge/app/source_sync.py"
    callers = set()
    for rel, fn, call in _calls():
        f = call.func
        bare = isinstance(f, ast.Name) and f.id == "retire" and rel == sync_file
        dotted = (
            isinstance(f, ast.Attribute)
            and f.attr == "retire"
            and isinstance(f.value, ast.Name)
            and f.value.id in SYNC_NAMES
        )
        if bare or dotted:
            callers.add((rel, fn))
    assert callers == {(sync_file, "retire_page")}


def test_the_census_finds_every_writer() -> None:
    """A writer renamed would leave the census checking nothing."""
    found = {_name(call) for rel, _, call in _calls() if _writes(rel, call)}
    assert found == WRITERS | {"_new_row"}
