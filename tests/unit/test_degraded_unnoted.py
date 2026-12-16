"""Every broad `except`, and every `except TimeoutError` or gateway refusal
(`ModelCallRefused`) that does not raise, in the code, memory, knowledge and tracker
apps and the LLM clients either names its fallback in `degraded` or is listed, with why
it need not, in `degraded_unnoted.txt`; and every fallback that feeds provider health
names a provider whose success clears it.

The scan reads each handler and gather branch on its own, so it does not see a result
tested in another function, `asyncio.wait`, an `isinstance` filter that keeps the
successes, an exception test inside a `BoolOp`, a handler of another narrow exception, or
which call of a noting helper runs."""

from __future__ import annotations

import ast
import functools
from pathlib import Path

from server.core.paths import REPO_ROOT

_DIRS = (
    "server/code/app",
    "server/memory/app",
    "server/knowledge/app",
    "server/tracker/app",
    "server/llm",
    "server/core/vectors/index",
)
_INDEX = "server/code/app/index/"
_INDEX_PKG = "server.code.app.index"
# The ingest pass that `code.refresh` and the ingest worker run, with the per-file
# ingest it alone calls (`bootstrap.index_slice` is the pass's): it writes the index,
# and its notes reach no answer, like the workers and stores outside these dirs.
_INGEST_PASS = {
    "ingest_pass",
    "pass_stream",
    "entry_lock",
    "erasing",
    "ingest",
    "ingest_chunks",
    "ingest_edges",
    "ingest_reconcile",
    "ingest_resolve",
    "round_reads",
    "pass_fetch",
    "compiler_tier",
    "dependents",
    "describe",
    "embed_reuse",
    "embed_text",
}
_ALLOWLIST = Path(__file__).with_name("degraded_unnoted.txt")
_CATEGORIES = {
    # a cache, memo or precomputed read that falls back to the live read
    "cache_fallback",
    # another source or path answers in full
    "full_answer_fallback",
    # a write or a side effect; the answer read is whole
    "write",
    # spans, metrics, logs, ledgers
    "telemetry",
    # a settings lookup that falls back to its default
    "settings",
    # no response path: a background pass, startup or cleanup in an app module
    "logged_only_nonanswer",
    # the caller names the fallback from what the handler returns (the comment says where)
    "noted_by_caller",
    # a timeout of the request's own deadline or budget: the budget working, not a fallback
    "deadline",
    # a security or privacy check that cannot be read refuses, as it does when it refuses
    "fail_closed",
    # what the handler returns is the answer itself, not a fallback (the comment says why)
    "answer",
}
_NOTES = {"partial", "note", "restore"}
_EXCEPTION_TYPES = {"Exception", "BaseException"}


def _broad(h: ast.ExceptHandler) -> bool:
    if h.type is None:
        return True
    names = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
    return any(isinstance(n, ast.Name) and n.id in _EXCEPTION_TYPES for n in names)


def _narrow(h: ast.ExceptHandler) -> str | None:
    """`timeout` for `except TimeoutError` or `asyncio.TimeoutError`, `refused` for a
    gateway's refusal for the caller (`ModelCallRefused`, or its `ModelCallDeferred`),
    alone or in a tuple; None for any other handler."""
    names = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
    kinds = {
        n.id if isinstance(n, ast.Name) else n.attr
        for n in names
        if isinstance(n, ast.Name | ast.Attribute)
    }
    if "TimeoutError" in kinds:
        return "timeout"
    return "refused" if kinds & {"ModelCallRefused", "ModelCallDeferred"} else None


def _is_degradations(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id.lstrip("_") == "degradations"


def _calls_note(nodes: list[ast.AST], helpers: set[str], failure: str | None) -> bool:
    """A call among `nodes` names the fallback: `degradations.partial` / `note` / `restore`,
    a function of the same module that calls one (`helpers`), or `caller_text` of the
    failure (`failure`; None for any), which keeps its text for the answer: a kept
    failure noted on each answer served from it, or a failure field of the response."""
    for n in nodes:
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        if isinstance(f, ast.Attribute) and f.attr in _NOTES and _is_degradations(f.value):
            return True
        if isinstance(f, ast.Name) and f.id in helpers:
            return True
        if isinstance(f, ast.Name) and f.id == "caller_text":
            if failure is None or any(isinstance(a, ast.Name) and a.id == failure for a in n.args):
                return True
    return False


def _statements(body: list[ast.stmt]) -> list[ast.AST]:
    return list(ast.walk(ast.Module(body=body, type_ignores=[])))


def _notes(h: ast.ExceptHandler, helpers: set[str]) -> bool:
    """The handler always raises (a `raise` among its own statements, not under an `if`)
    or names its fallback (`_calls_note`, with `caller_text` of the caught error)."""
    if any(isinstance(s, ast.Raise) for s in h.body):
        return True
    return _calls_note(_statements(h.body), helpers, h.name or "")


def _branch_notes(branch: list[ast.stmt] | ast.expr, helpers: set[str]) -> bool:
    """A fallback branch raises (a statement of its own) or names its fallback."""
    if isinstance(branch, list):
        if any(isinstance(s, ast.Raise) for s in branch):
            return True
        return _calls_note(_statements(branch), helpers, None)
    return _calls_note(list(ast.walk(branch)), helpers, None)


def _noting_helpers(tree: ast.Module) -> set[str]:
    """The module's own functions whose body calls `degradations` itself."""
    return {
        fn.name
        for fn in tree.body
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _calls_note(_own_nodes(fn), set(), "")
    }


def _tests_exception(node: ast.expr) -> bool:
    """`isinstance(x, Exception | BaseException)` somewhere in `node`."""
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "isinstance":
            if len(n.args) == 2:
                kinds = n.args[1].elts if isinstance(n.args[1], ast.Tuple) else [n.args[1]]
                if any(isinstance(k, ast.Name) and k.id in _EXCEPTION_TYPES for k in kinds):
                    return True
    return False


def _own_nodes(fn: ast.AST) -> list[ast.AST]:
    """The nodes of `fn`'s own body, without those of the functions defined in it."""
    out: list[ast.AST] = []
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        n = todo.pop()
        out.append(n)
        if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            todo.extend(ast.iter_child_nodes(n))
    return out


def _gather_fallbacks(fn: ast.AST, helpers: set[str]) -> list[bool]:
    """In a function that gathers with `return_exceptions=True`, each branch that tests a
    result for an exception, in source order: whether the branch taken for an exception
    raises or names its fallback. A conditional expression's branch can only name it by a
    call in that expression; a comprehension filter that drops exceptions
    (`if not isinstance(...)`) never does."""
    own = _own_nodes(fn)
    if not any(
        isinstance(n, ast.keyword)
        and n.arg == "return_exceptions"
        and isinstance(n.value, ast.Constant)
        and n.value.value is True
        for n in own
    ):
        return []
    sites: list[tuple[int, int, bool]] = []
    for n in own:
        if isinstance(n, (ast.If, ast.IfExp)) and _tests_exception(n.test):
            negated = isinstance(n.test, ast.UnaryOp) and isinstance(n.test.op, ast.Not)
            branch = n.orelse if negated else n.body
            sites.append((n.lineno, n.col_offset, _branch_notes(branch, helpers)))
        elif isinstance(n, ast.comprehension) and any(
            isinstance(i, ast.UnaryOp) and isinstance(i.op, ast.Not) and _tests_exception(i)
            for i in n.ifs
        ):
            sites.append((n.target.lineno, n.target.col_offset, False))
    return [noted for _, _, noted in sorted(sites)]


@functools.cache
def _trees() -> dict[str, ast.Module]:
    return {
        str(path.relative_to(REPO_ROOT)): ast.parse(path.read_text())
        for d in _DIRS
        for path in sorted((REPO_ROOT / d).rglob("*.py"))
    }


def _index_modules_imported(tree: ast.Module) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module == _INDEX_PKG:
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and (n.module or "").startswith(_INDEX_PKG + "."):
            out.add(str(n.module).split(".")[4])
        elif isinstance(n, ast.Import):
            out |= {a.name.split(".")[4] for a in n.names if a.name.startswith(_INDEX_PKG + ".")}
    return out


def _scanned_index_modules() -> set[str]:
    """The `server/code/app/index/` modules a request runs: those the scanned apps import
    from outside the package, and those these import in turn, except the ingest pass."""
    trees = _trees()
    todo: set[str] = set()
    for rel, tree in trees.items():
        if not rel.startswith(_INDEX):
            todo |= _index_modules_imported(tree)
    seen: set[str] = set()
    while todo:
        m = todo.pop()
        if m in seen or m in _INGEST_PASS:
            continue
        seen.add(m)
        tree = trees.get(f"{_INDEX}{m}.py")
        if tree is not None:
            todo |= _index_modules_imported(tree)
    return {f"{_INDEX}{m}.py" for m in seen}


def _unnoted() -> list[str]:
    """`path::enclosing.qualname::ordinal` of each broad handler that notes nothing, the
    ordinal counting the broad handlers of that function in source order;
    `path::enclosing.qualname::timeout::ordinal` of each timeout handler that notes
    nothing, counted the same way among that function's timeout handlers (`refused` for
    a gateway refusal's); and
    `path::enclosing.qualname::gather::ordinal` of each exception branch over a
    `return_exceptions=True` result that notes nothing, counted the same way."""
    out: list[str] = []
    scanned_index = _scanned_index_modules()
    for rel, tree in _trees().items():
        if rel.startswith(_INDEX) and rel not in scanned_index:
            continue
        counts: dict[str, int] = {}
        helpers = _noting_helpers(tree)

        def visit(
            node: ast.AST,
            qual: str,
            rel: str = rel,
            counts: dict = counts,
            helpers: set[str] = helpers,
        ) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    q = f"{qual}.{child.name}" if qual else child.name
                    for i, noted in enumerate(_gather_fallbacks(child, helpers), 1):
                        if not noted:
                            out.append(f"{rel}::{q}::gather::{i}")
                    visit(child, q)
                    continue
                if isinstance(child, ast.ExceptHandler) and _broad(child):
                    q = qual or "<module>"
                    counts[q] = counts.get(q, 0) + 1
                    if not _notes(child, helpers):
                        out.append(f"{rel}::{q}::{counts[q]}")
                elif (
                    isinstance(child, ast.ExceptHandler) and child.type and (kind := _narrow(child))
                ):
                    q = f"{qual or '<module>'}::{kind}"
                    counts[q] = counts.get(q, 0) + 1
                    if not _notes(child, helpers):
                        out.append(f"{rel}::{q}::{counts[q]}")
                visit(child, qual)

        visit(tree, "")
    return out


def _allowlist() -> dict[str, str]:
    entries: dict[str, str] = {}
    for raw in _ALLOWLIST.read_text().splitlines():
        line, _, why = raw.partition("#")
        line = line.strip()
        if not line:
            continue
        key, category = line.split()
        assert key not in entries, f"listed twice: {key}"
        assert category in _CATEGORIES, f"{key}: unknown category {category!r}"
        if category in ("noted_by_caller", "answer"):
            assert why.strip(), f"{key}: a {category} entry says where or why in its comment"
        entries[key] = category
    return entries


def test_every_broad_handler_notes_its_fallback_or_says_why_it_need_not() -> None:
    """A handler that serves a smaller answer calls `degradations.partial`; the rest are
    listed by category. The list only shrinks: an entry whose handler now notes, moved or
    is gone fails until it is removed."""
    found, listed = _unnoted(), _allowlist()
    missing = [k for k in found if k not in listed]
    stale = [k for k in listed if k not in set(found)]
    assert not missing, (
        "broad handlers that note nothing and are not in degraded_unnoted.txt: note the "
        "fallback with degradations.partial, or list it with its category:\n" + "\n".join(missing)
    )
    assert not stale, "degraded_unnoted.txt lists handlers that note or are gone:\n" + "\n".join(
        stale
    )


@functools.cache
def _server_trees() -> dict[str, ast.Module]:
    return {
        str(p.relative_to(REPO_ROOT)): ast.parse(p.read_text())
        for p in (REPO_ROOT / "server").rglob("*.py")
    }


def _note_calls(tree: ast.AST) -> list[tuple[ast.Call, bool]]:
    """Each `degradations.note` call, and whether it feeds provider health (no
    `health=False`)."""
    out: list[tuple[ast.Call, bool]] = []
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
            continue
        if n.func.attr != "note" or not _is_degradations(n.func.value):
            continue
        health = next((k.value for k in n.keywords if k.arg == "health"), None)
        out.append((n, not (isinstance(health, ast.Constant) and health.value is False)))
    return out


def _health_notes(tree: ast.AST) -> list[tuple[int, str | None]]:
    """(line, provider literal or None) of each `degradations.note` that feeds provider
    health."""
    out: list[tuple[int, str | None]] = []
    for n, health in _note_calls(tree):
        if not health:
            continue
        first = n.args[0] if n.args else None
        literal = first.value if isinstance(first, ast.Constant) else None
        out.append((n.lineno, literal if isinstance(literal, str) else None))
    return out


def _cleared_by_success(trees: dict[str, ast.Module]) -> set[str]:
    """The provider names a `record_success("<name>")` call clears."""
    names: set[str] = set()
    for tree in trees.values():
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "record_success":
                if n.args and isinstance(n.args[0], ast.Constant):
                    names.add(str(n.args[0].value))
    return names


def test_a_fallback_counted_in_provider_health_names_a_provider_a_success_clears() -> None:
    """`ops.incidents` and `/v1/health` list a provider whose last call failed until a
    later success clears it. A note that feeds that state names a provider that also
    records its successes; a store read or a handler's step uses `partial`, or it would
    read failing for the whole window after one fallback."""
    trees = _server_trees()
    cleared = _cleared_by_success(trees)
    bad = [
        f"{rel}:{line} {provider!r}"
        for rel, tree in trees.items()
        for line, provider in _health_notes(tree)
        if provider not in cleared
    ]
    assert not bad, "health-counted notes no success clears (use degradations.partial):\n" + (
        "\n".join(bad)
    )


def test_a_fallback_kept_out_of_provider_health_is_noted_with_partial() -> None:
    """`partial` is the one spelling of a note provider health does not count (a store
    read, a handler's step, a provider whose client counted the failure), so a reader and
    the scan above find every such note by one name."""
    bad = [
        f"{rel}:{n.lineno}"
        for rel, tree in _server_trees().items()
        for n, health in _note_calls(tree)
        if not health
    ]
    assert not bad, "notes spelled note(..., health=False) (use degradations.partial):\n" + (
        "\n".join(bad)
    )
