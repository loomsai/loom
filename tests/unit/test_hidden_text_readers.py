"""Every read of document text says how its text is served (L10 §8.12).

An `ast` scan of `server/` lists each store function that reads document or chunk text:
its SQL selects `content` or `content_preview` from `loom.documents` or `content` from
`loom.chunks` (string constants, f-strings and the module constants they name), reads the
Postgres head row's text, takes a `columns=` argument a caller passes `content` to, or
returns a row model with a `content` field. Each place outside the store packages that
names one of them must sit in a function carrying one of:

- `# served: hidden_text.served`: its text goes through `hidden_text.served` (or a list
  preview through `hidden_text.preview`), or its chunks through the `hidden = 0` scope;
- `# person-only: <why>`: a person's or an admin's read of the stored text whole;
- `# not served: <why>`: no text reaches a caller (a write's prior row, a size, a hash).

A new reader, or a new caller of one, without a comment fails here with its file and line.
The fixture tree under `fixtures/hidden_readers/` holds a Postgres reader and a
`columns=` reader with unmarked callers, so a pattern the scan stops seeing fails too.
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "hidden_readers"
MARKS = ("# served: hidden_text.served", "# person-only:", "# not served:")

# A size or a hash of the text is no read of it.
_NOT_SIZE = r"(?<!length\()(?<!lengthUTF8\()"
DOCUMENT_TEXT = re.compile(_NOT_SIZE + r"\b(content(?!\.size)|content_preview)\b")
CHUNK_TEXT = re.compile(_NOT_SIZE + r"\b(content(?!\.size)|content_lc)\b")
FROM_DOCUMENTS = re.compile(r"FROM\s+loom\.documents\b")
FROM_CHUNKS = re.compile(r"FROM\s+loom\.chunks\b")
HEAD_TEXT = re.compile(r"(?<!octet_length\()(?<![\w.])(?:h\.)?row\s*->>?\s*'content'")
HEAD_ROW = re.compile(r"\bSELECT\s+(?:h\.)?row\s+FROM\s+loom\.knowledge_heads")
TEXT_COLUMNS = frozenset({"content", "content_preview"})

Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class _Module:
    path: Path
    text: str

    @functools.cached_property
    def tree(self) -> ast.Module:
        return ast.parse(self.text)

    @functools.cached_property
    def lines(self) -> list[str]:
        return self.text.splitlines()


@dataclass(frozen=True)
class Scan:
    readers: dict[tuple[str, str], tuple[str, ...]]  # (module, function) -> why
    unmarked: list[str]  # "<path>:<line> <function> names <module>.<reader>"


def _modules(root: Path) -> dict[str, _Module]:
    out = {}
    for path in sorted((root / "server").rglob("*.py")):
        rel = path.relative_to(root)
        name = ".".join(rel.with_suffix("").parts).removesuffix(".__init__")
        out[name] = _Module(rel, path.read_text(encoding="utf-8"))
    return out


def _is_store(module: str) -> bool:
    return ".store." in module + "."


def _strings(node: ast.AST) -> list[str]:
    return [
        n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def _constants(tree: ast.Module) -> dict[str, str]:
    """Each module-level name bound to strings (a column list, a statement part)."""
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            parts = _strings(node.value)
            for t in targets:
                if isinstance(t, ast.Name) and parts:
                    out[t.id] = " ".join(parts)
    return out


def _imports(
    tree: ast.Module, modules: Collection[str]
) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    """Names bound to a module, and names bound to a module's function, anywhere in it."""
    as_module: dict[str, str] = {}
    as_function: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    as_module[a.asname] = a.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                full = f"{node.module}.{a.name}"
                if full in modules:
                    as_module[a.asname or a.name] = full
                else:
                    as_function[a.asname or a.name] = (node.module, a.name)
    return as_module, as_function


def _text_models(modules: dict[str, _Module]) -> set[str]:
    """Row models with a `content` field in the store modules over documents or chunks;
    an insert row is a write's payload, not a read."""
    out = set()
    for name, m in modules.items():
        if not _is_store(name) or not ("loom.documents" in m.text or "loom.chunks" in m.text):
            continue
        for c in m.tree.body:
            if isinstance(c, ast.ClassDef) and not c.name.endswith("InsertRow"):
                fields = {
                    s.target.id
                    for s in c.body
                    if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)
                }
                if "content" in fields:
                    out.add(c.name)
    return out


def _why(fn: Function, constants: dict[str, str], models: set[str]) -> list[str]:
    doc = ast.get_docstring(fn, clean=False)
    texts = [t for t in _strings(fn) if t != doc]
    texts += [
        constants[n.id] for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id in constants
    ]
    sql = " ".join(texts)
    why = []
    if FROM_DOCUMENTS.search(sql) and DOCUMENT_TEXT.search(sql):
        why.append("selects documents text")
    if FROM_CHUNKS.search(sql) and CHUNK_TEXT.search(sql):
        why.append("selects chunk text")
    heads = "loom.knowledge_heads" in sql and (
        HEAD_ROW.search(sql) or any(t.strip() == "h.row" for t in texts)
    )
    if HEAD_TEXT.search(sql) or heads:
        why.append("reads the Postgres head's text")
    returned = ast.unparse(fn.returns) if fn.returns else ""
    if any(re.search(rf"\b{m}\b", returned) for m in models):
        why.append("returns a row with its text")
    return why


def _resolve(
    node: ast.AST, as_module: dict[str, str], as_function: dict[str, tuple[str, str]]
) -> tuple[str, str] | None:
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in as_module
    ):
        return as_module[node.value.id], node.attr
    if isinstance(node, ast.Name) and node.id in as_function:
        return as_function[node.id]
    return None


def _may_name(text: str, functions: Collection[tuple[str, str]]) -> bool:
    """Whether `text` holds the name of one of `functions` and of its module."""
    return any(f in text and module.rpartition(".")[2] in text for module, f in functions)


def scan(root: Path) -> Scan:
    modules = _modules(root)
    models = _text_models(modules)
    readers: dict[tuple[str, str], list[str]] = {}
    with_columns: set[tuple[str, str]] = set()
    for name, m in modules.items():
        if not _is_store(name):
            continue
        constants = _constants(m.tree)
        for fn in m.tree.body:
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if why := _why(fn, constants, models):
                readers[(name, fn.name)] = why
            if any(a.arg == "columns" for a in [*fn.args.args, *fn.args.kwonlyargs]):
                with_columns.add((name, fn.name))
    imports = functools.cache(lambda name: _imports(modules[name].tree, modules))
    for name, m in modules.items():
        # Read as text first: parsing every module is slow.
        if "columns=" not in m.text or not _may_name(m.text, with_columns):
            continue
        for node in ast.walk(m.tree):
            if not isinstance(node, ast.Call):
                continue
            target = _resolve(node.func, *imports(name))
            if target not in with_columns:
                continue
            for kw in node.keywords:
                if kw.arg == "columns" and TEXT_COLUMNS & set(_strings(kw.value)):
                    readers.setdefault(target, []).append("is passed a text column")
    unmarked = []
    for name, m in modules.items():
        if _is_store(name) or not _may_name(m.text, readers):
            continue
        parents = {
            child: parent for parent in ast.walk(m.tree) for child in ast.iter_child_nodes(parent)
        }
        for node in ast.walk(m.tree):
            if isinstance(node, ast.Name) and isinstance(parents.get(node), ast.Attribute):
                continue
            target = _resolve(node, *imports(name))
            if target not in readers:
                continue
            fn = parents.get(node)
            while fn is not None and not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                fn = parents.get(fn)
            lines = m.lines[fn.lineno - 1 : fn.end_lineno] if fn else m.lines[: node.lineno]
            if not any(mark in line for line in lines for mark in MARKS):
                where = fn.name if fn else "<module>"
                unmarked.append(f"{m.path}:{node.lineno} {where} names {'.'.join(target)}")
    return Scan({k: tuple(v) for k, v in readers.items()}, sorted(unmarked))


@functools.cache
def _repo() -> Scan:
    return scan(REPO)


def test_every_reader_of_document_text_says_how_its_text_is_served() -> None:
    found = _repo()
    assert not found.unmarked, (
        "each function below reads document text: say how its text is served with a "
        "comment `# served: hidden_text.served`, `# person-only: <why>` or "
        "`# not served: <why>` in it:\n" + "\n".join(found.unmarked)
    )


def test_the_scan_sees_the_readers_of_document_text() -> None:
    readers = _repo().readers
    for reader in [
        ("server.knowledge.store.documents", "get_one"),
        ("server.knowledge.store.documents", "list_with_chunk_counts"),
        ("server.knowledge.store.chunks", "list_for_doc"),
        ("server.knowledge.store.document_grep", "grep_texts"),
        ("server.knowledge.store.pg_documents", "heads"),
        ("server.knowledge.store.source_documents", "contents"),
        ("server.knowledge.store.source_documents", "list_projection"),
        ("server.knowledge.store.past_time", "passages_named"),
    ]:
        assert reader in readers, reader


def test_the_scan_reports_a_postgres_reader_and_a_columns_reader() -> None:
    found = scan(FIXTURE)
    store = "server.knowledge.store.heads_text"
    assert found.readers[(store, "head_text")] == ("reads the Postgres head's text",)
    assert found.readers[(store, "projected")] == ("is passed a text column",) * 2
    calls = Path("server/knowledge/app/reads.py")
    assert found.unmarked == [
        f"{calls}:10 head_text_unmarked names {store}.head_text",
        f"{calls}:14 projected_unmarked names {store}.projected",
    ]
