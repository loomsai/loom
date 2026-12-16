"""Symbol lookup shared by every structural op: a name, a symbol id or a
`path:line` to definition rows, the near misses of a name that resolved nothing, and
the chunk body and file row of a definition.
"""

from __future__ import annotations

import logging
import re
from difflib import get_close_matches
from typing import Any, NamedTuple

from server.code.api.models_common import _safe_path
from server.code.app.common import repo_relative
from server.code.app.index import symbol_forms
from server.code.app.symbol.edit_reads_gate import gather_edit_reads
from server.code.domain.symbol_body import complete_source_span
from server.code.store.index import CodeRepo
from server.code.store.index.symbols import FUNCTION_KINDS
from server.embedding.embedder import served_model_label
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)


async def _resolve_symbols(
    repo: CodeRepo, org: str, ns: str, *, symbol_id: str, name: str
) -> list[dict[str, Any]]:
    if symbol_id:
        return await repo.symbols_by_ids(org, ns, [symbol_id])
    loc = _parse_location(name)
    if loc:
        # `path:line` — the innermost function containing the line, the
        # shape a grep hit or a review comment arrives in.
        return await _symbols_at_location(repo, org, ns, *loc)
    file_symbol = _parse_file_symbol(name)
    if file_symbol:
        path, local = file_symbol
        rows = await _file_symbol_rows(repo, org, ns, path=path, local=local, written=name)
        return symbol_forms.mark(rows, "file_symbol")
    if name:
        rows = await repo.symbols_by_name(org, ns, name)
        if rows:
            return rows
        # An over-qualified form (`(anonymous namespace)::` segments, a namespace the
        # definition does not carry) binds when exactly one definition fits; the rows
        # carry `resolved_by`.
        rows, resolved_by = await symbol_forms.resolve_tolerant(repo, org, ns, name)
        return symbol_forms.mark(rows, resolved_by)
    return []


async def _file_symbol_rows(
    repo: CodeRepo, org: str, ns: str, *, path: str, local: str, written: str
) -> list[dict[str, Any]]:
    rows = await repo.symbols_by_name(org, ns, local, path=path)
    anchored = written.strip().replace("\\", "/").startswith(("/", "./"))
    if rows or anchored or "/" not in path or not _safe_path(path):
        return rows
    # A live exact path still constrains the lookup when it lacks the symbol.
    if await repo.file_rows_for_paths(org, ns, [path]):
        return []
    matches = (await repo.paths_by_suffix(org, ns, [path], limit=2)).get(path, [])
    if len(matches) != 1:
        return []
    return await repo.symbols_by_name(org, ns, local, path=matches[0])


def _parse_location(name: str) -> tuple[str, int] | None:
    """`src/Foo.cpp:123` -> ("src/Foo.cpp", 123); None for a symbol name.
    Requires a file extension so `ns::f` and `Foo:12`-style names never
    parse as locations."""
    m = _FILE_LINE.match(repo_relative(name))
    if not m:
        return None
    return m.group("path"), int(m.group("line"))


def _parse_file_symbol(name: str) -> tuple[str, str] | None:
    """An explicit filename constrains a named definition; namespace separators do not."""
    match = _FILE_SYMBOL.match(repo_relative(name))
    if not match:
        return None
    return match.group("path"), match.group("name")


def _extent(row: dict[str, Any]) -> tuple[int, int]:
    """A row's first and last line, 0 where the row has none."""
    return int(row.get("start_line") or 0), int(row.get("end_line") or 0)


def _containing(rows: list[dict[str, Any]], line: int) -> list[dict[str, Any]]:
    """The rows whose span contains `line`, tightest first (a lambda's enclosing function
    beats the file-level one); ties keep their input order. A single-line span (scip) only
    contains its own line."""
    inside = [row for row in rows if _extent(row)[0] <= line <= _extent(row)[1]]
    return sorted(inside, key=lambda row: _extent(row)[1] - _extent(row)[0])


def _innermost(rows: list[dict[str, Any]], line: int) -> dict[str, Any] | None:
    """The tightest span containing `line`, None when none does."""
    inside = _containing(rows, line)
    return inside[0] if inside else None


async def _symbols_at_location(
    repo: CodeRepo, org: str, ns: str, path: str, line: int
) -> list[dict[str, Any]]:
    """The innermost function span containing `path:line` (a lambda, then its enclosing
    function), one row per definition (`definitions_at_head`). Other definitions of the
    name in other files, such as a declaration in a header, are not the code at that
    line."""
    rows = await definitions_at_head(repo, org, ns, [path])
    return definitions_at_lines(rows, [line])[line]


def definitions_at_lines(
    rows: list[dict[str, Any]], lines: list[int]
) -> dict[int, list[dict[str, Any]]]:
    """`_containing(rows, line)[:2]` for each of `lines` of one file, from one sort of its
    rows: a sweep up the lines keeps only the rows open at each, so a diff's runs cost the
    rows plus each run's nesting, not rows times runs."""
    spans = [_extent(row) for row in rows]
    by_start = sorted(range(len(rows)), key=lambda i: spans[i][0])
    at: dict[int, list[dict[str, Any]]] = {}
    open_rows: list[int] = []
    opened = 0
    for line in sorted(set(lines)):
        while opened < len(by_start) and spans[by_start[opened]][0] <= line:
            open_rows.append(by_start[opened])
            opened += 1
        open_rows = [i for i in open_rows if spans[i][1] >= line]
        # tightest first, ties in the rows' order, as `_containing` sorts them
        tightest = sorted(open_rows, key=lambda i: (spans[i][1] - spans[i][0], i))
        at[line] = [rows[i] for i in tightest[:2]]
    return at


# How many near misses a not_found name or `path:line` lists.
# not a setting: part of a not_found answer's shape, not an operator's knob
_NEAR_LIMIT = 10


def line_candidates(rows: list[dict[str, Any]], line: int) -> list[dict[str, Any]]:
    """The candidates `near_misses` gives a line of a file in no definition, from the
    file's `rows`."""
    return [_near_miss(row) for row in _nearest(rows, line, limit=_NEAR_LIMIT)]


class AtLine(NamedTuple):
    """What a `path:line` finds: the definitions containing the line, innermost first, and
    every definition of its file, for the candidates of a line in none."""

    rows: list[dict[str, Any]]
    file_rows: list[dict[str, Any]]


async def symbols_at_locations(
    repo: CodeRepo, org: str, ns: str, locations: list[tuple[str, int]]
) -> dict[tuple[str, int], AtLine]:
    """For each `(path, line)`, the rows `_symbols_at_location` gives it and its file's
    rows. One read per distinct file, at most eight side by side, each keeping the row
    bound of a read of it alone; one sweep of a file's rows places all its lines, as a
    diff can place hundreds."""
    file_lines: dict[str, list[int]] = {}
    for path, line in locations:
        file_lines.setdefault(path, []).append(line)
    paths = list(file_lines)

    async def read_file(path: str) -> list[dict[str, Any]]:
        return await definitions_at_head(repo, org, ns, [path])

    at: dict[tuple[str, int], AtLine] = {}
    for path, rows in zip(paths, await gather_edit_reads(paths, read_file), strict=True):
        containing = definitions_at_lines(rows, file_lines[path])
        for line in file_lines[path]:
            at[path, line] = AtLine(containing[line], rows)
    return at


# Rows of both tiers per read statement; the parser tier sorts first, so a cut drops
# compiler rows first.
# not a setting: a bound on one read, not a tunable
_FILE_DEFINITIONS = 5000


async def definitions_at_head(
    repo: CodeRepo, org: str, ns: str, paths: list[str]
) -> list[dict[str, Any]]:
    """The definitions of `paths` at the indexed head, one row per definition. The parser
    re-reads every changed file; the compiler index runs less often. In a file the parser
    reads, parser rows and the rows `_prefer_scip` joined (`tier_ids`) are the
    definitions, and a compiler row left over only lends its ids (`_lent`). In a file
    without parser rows the compiler rows are."""
    return owning(await lent_definitions(repo, org, ns, paths, kinds=FUNCTION_KINDS))


async def lent_definitions(
    repo: CodeRepo, org: str, ns: str, paths: list[str], *, kinds: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Every function row of `paths` read with its revision, compiler rows left over
    included, after the lending of `_lent`."""
    read = await repo.functions_for_paths(
        org, ns, paths, limit=_FILE_DEFINITIONS, kinds=kinds, with_revision=True
    )
    return _lent(read)


def owning(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows of `lent_definitions` that are definitions (`definitions_at_head`)."""
    by_path: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_path.setdefault(str(row["path"]), []).append(row)
    out: list[dict[str, Any]] = []
    for here in by_path.values():
        parsed = [row for row in here if not _is_compiler(row) or _joined(row)]
        out += parsed or here
    return out


def _lent(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`rows` with the ids of the compiler rows `_prefer_scip` left unjoined lent to the
    parser rows of their qualified name (`_definition_key`) in the same file. Their
    spans, written by an older index run, may describe an older file, so they claim no
    line; they carry the call edges. A name with one row in each tier is one definition
    (`_twin`). A name with several definitions in a tier lends every overload's compiler
    ids to each of its parser rows (`_with_ids`), since line numbers cannot tell which is
    which once the file changed."""
    parsers: dict[tuple[str, str], list[dict[str, Any]]] = {}
    compilers: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        if _joined(row):
            continue
        group = compilers if _is_compiler(row) else parsers
        group.setdefault((str(row["path"]), _definition_key(row)), []).append(row)
    finished: dict[int, dict[str, Any]] = {}
    for key, named in parsers.items():
        lenders = compilers.get(key, [])
        if len(named) == len(lenders) == 1:
            finished[id(named[0])] = _twin(named[0], lenders[0])
        elif lenders:
            finished.update((id(row), _with_ids(row, lenders)) for row in named)
    return [finished.get(id(row)) or dict(row) for row in rows]


# One template argument list with no list inside it; `<=>` names an operator.
_TEMPLATE_ARGUMENTS = re.compile(r"<(?!=>)[^<>]*>")


def _definition_key(row: dict[str, Any]) -> str:
    """The qualified name both tiers spell alike: anonymous namespaces, the file's own
    path and template argument lists dropped (the compiler tier scopes a file-local name
    under `$anonymous_namespace_<path>` or, for a `static` one, under the path itself,
    and names a member of a template without its arguments)."""
    path = str(row.get("path") or "")
    segments = str(row.get("qualified_name") or "").split("::")
    name = "::".join(
        part for part in segments if not symbol_forms.is_anonymous(part) and part != path
    )
    dropped = 1
    while dropped:  # innermost first: `A<B<int>>` takes two passes
        name, dropped = _TEMPLATE_ARGUMENTS.subn("", name)
    return name


def _twin(parser: dict[str, Any], compiler: dict[str, Any]) -> dict[str, Any]:
    """One definition's two rows as one: the compiler identity, which carries the call
    edges, with the parser's extent, commit and signature, read from the live file (a
    compiler signature can be an overload placeholder)."""
    return {
        **compiler,
        "tier_ids": list(dict.fromkeys((str(compiler["symbol_id"]), str(parser["symbol_id"])))),
        "start_line": parser["start_line"],
        "end_line": parser["end_line"],
        "extent_commit": parser["extent_commit"],
        "signature": parser.get("signature") or compiler.get("signature", ""),
    }


def _with_ids(parser: dict[str, Any], compilers: list[dict[str, Any]]) -> dict[str, Any]:
    """A parser row of an overloaded name with every overload's compiler ids in
    `overload_ids`: the call and test walks seed them (`walk_ids`), as a lookup by name
    reaches them, while the row's own ids (`tier_ids`) stay its own, so what is measured
    of it, such as a coverage run's lines, is its own extent."""
    ids = [str(c["symbol_id"]) for c in compilers]
    return {
        **parser,
        "overload_ids": [sid for sid in dict.fromkeys(ids) if sid != str(parser["symbol_id"])],
    }


def _is_compiler(row: dict[str, Any]) -> bool:
    return str(row["tier"]) == "scip"


def _joined(row: dict[str, Any]) -> bool:
    """A row `_prefer_scip` made of both tiers' rows of one definition."""
    return bool(row.get("tier_ids"))


async def _functions_near(
    repo: CodeRepo, org: str, ns: str, path: str, line: int, *, limit: int = _NEAR_LIMIT
) -> list[dict[str, Any]]:
    """Functions in `path` ordered by distance to `line` — the candidates
    for a path:line lookup that landed at file scope, read as the lookup reads the file
    (`definitions_at_head`), so a stale compiler row is not the nearest."""
    return _nearest(await definitions_at_head(repo, org, ns, [path]), line, limit=limit)


def _nearest(rows: list[dict[str, Any]], line: int, *, limit: int) -> list[dict[str, Any]]:
    """`rows` ordered by distance to `line`, the first `limit`."""

    def dist(r: dict[str, Any]) -> int:
        lo, hi = _extent(r)
        return 0 if lo <= line <= hi else min(abs(line - lo), abs(line - hi))

    return sorted(rows, key=dist)[:limit]


def _near_outline_names(
    outline: list[dict[str, Any]], name: str, *, limit: int
) -> list[dict[str, Any]]:
    query = re.split(r"::|\.", name.casefold())
    by_name: dict[str, dict[str, dict[str, Any]]] = {}
    for row in outline:
        qualified = str(row["qualified_name"])
        suffix = re.split(r"::|\.", qualified.casefold())[-len(query) :]
        key = "::".join(suffix)
        by_name.setdefault(key, {}).setdefault(qualified, row)
    matched = get_close_matches("::".join(query), by_name, n=limit)
    return [row for key in matched for row in by_name[key].values()][:limit]


async def near_misses(
    repo: CodeRepo,
    org: str,
    ns: str,
    name: str,
    *,
    fallback: str = "",
    limit: int = _NEAR_LIMIT,
) -> list[dict[str, Any]]:
    """Suggest declarations related to the missed name or source line."""
    loc = _parse_location(name)
    file_symbol = _parse_file_symbol(name)
    if loc:
        fuzzy = await _functions_near(repo, org, ns, *loc)
    elif file_symbol:
        path, local = file_symbol
        needle = local.split("::")[-1].rsplit(".", 1)[-1]
        fuzzy = await repo.symbols_fuzzy(org, ns, needle or fallback, path=path, limit=limit)
        if not fuzzy and needle:
            # A guessed or mistyped name can miss substring search. The file the
            # caller provided bounds the recovery to its own declarations.
            outline = await repo.outline_for_path(org, ns, path)
            fuzzy = _near_outline_names(outline, local, limit=limit)
    else:
        fuzzy = await repo.symbols_fuzzy(org, ns, name.split("::")[-1] or fallback)
    return [_near_miss(r) for r in fuzzy[:limit]]


def _near_miss(r: dict[str, Any]) -> dict[str, Any]:
    """A row as a `near_misses` candidate."""
    start, end = _extent(r)
    return {
        "qualified_name": str(r["qualified_name"]),
        "path": str(r["path"]),
        "kind": str(r.get("kind") or "function"),
        "tier": str(r["tier"]),
        "start_line": start,
        "end_line": end,
    }


async def symbol_body(
    repo: CodeRepo,
    org: str,
    ns: str,
    sym: dict[str, Any],
    *,
    model: str | None = None,
    expected_commit: str | None = None,
) -> str:
    """The whole retained definition, or no body when completeness is not established."""
    path = str(sym["path"])
    start, end = int(sym.get("start_line") or 0), int(sym.get("end_line") or 0)
    if start <= 0 or end < start:
        return ""
    # Hydration reads the configured label's retained text, without constructing a
    # provider or letting missing credentials select another model's chunks.
    if model is None:
        if not settings.embedding_model:
            return ""
        model = served_model_label(settings.embedding_model)
    owner = None
    if (
        expected_commit is not None
        and _indexed_commit(sym.get("_extent_commit")) != expected_commit
    ):
        owner = [str(sym["symbol_id"]), *(sym.get("_tier_ids") or [])]
    if expected_commit is None:
        rows = await repo.source_chunks_for_span(org, ns, path, start, end, model)
    else:
        rows = await repo.source_chunks_for_span(
            org, ns, path, start, end, model, with_revision=True, owner=owner
        )
    if len(rows) > 400:
        return ""
    if expected_commit is not None:
        rows = (
            _owned_span_rows(rows, owner, start, end, expected_commit)
            if owner is not None
            else [
                row for row in rows if _indexed_commit(row.get("indexed_commit")) == expected_commit
            ]
        )
    # A one-line Python def may be the last line of its own decorated function
    # chunk. A mere compiler location inside a different unit still proves no body.
    own_declaration = (
        start == end
        and path.lower().endswith((".py", ".pyi", ".pyw"))
        and (
            len(rows) == 1
            and rows[0].get("kind") == "function"
            and int(rows[0]["end_line"]) == end
            and (
                str(sym.get("symbol_id") or "") in (rows[0].get("symbol_ids") or [])
                or bool(rows[0].get("scope") and rows[0]["scope"] == sym.get("qualified_name"))
            )
        )
    )
    return complete_source_span(rows, start, end, max_chars=0, own_declaration=own_declaration)


def _indexed_commit(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("ascii", "replace").rstrip("\0")
    return str(value or "").rstrip("\0")


def _owned_span_rows(
    rows: list[dict[str, Any]], owner: list[str], start: int, end: int, revision: str
) -> list[dict[str, Any]]:
    """An unchanged symbol can predate the newly indexed text it still describes."""
    owned = [
        row
        for row in rows
        if row.get("kind") == "function" and set(row.get("symbol_ids") or []).intersection(owner)
    ]
    if (
        not owned
        or any(_indexed_commit(row.get("indexed_commit")) != revision for row in owned)
        or min(int(row["start_line"]) for row in owned) != start
        or max(int(row["end_line"]) for row in owned) != end
    ):
        return []
    return owned


async def _file_row(repo: CodeRepo, org: str, ns: str, path: str) -> dict[str, Any] | None:
    """The live `code_files` row for `path`, None when the index holds none. Fail-open to
    None: a failed read may only lower a verdict (to `not_covered`), never raise it."""
    try:
        rows = await repo.live_files_for_path(org, ns, path)
    except Exception as e:  # noqa: BLE001 — a failed read only lowers the verdict
        degradations.partial("code_index", "file_row_unread", e)
        logger.debug("file-row read skipped: %s", e)
        return None
    return rows[0] if rows else None


def _seed_ids_of(seeds: list[dict[str, Any]]) -> list[str]:
    """Every id a walk from `seeds` seeds: each row's `walk_ids`."""
    return list(dict.fromkeys(sid for r in seeds for sid in walk_ids(r)))


def walk_ids(row: dict[str, Any]) -> list[str]:
    """The ids a walk from the definition `row` seeds: every tier's (`tier_ids`), and for
    an overload row of `definitions_at_head`, its file's compiler ids of the name
    (`overload_ids`)."""
    own = [str(sid) for sid in row.get("tier_ids") or [row["symbol_id"]]]
    return own + [str(sid) for sid in row.get("overload_ids") or ()]


# A repository path, with the brackets, parentheses and `@` that route and package
# directories use (`pages/[id]/index.ts`, `(admin)/`, `@scope/`).
_PATH = r"(?P<path>[\w./+@()\[\]-]+\.[A-Za-z0-9]+)"
_FILE_SYMBOL = re.compile(rf"^{_PATH}:(?P<name>[A-Za-z_~].*)$")
_FILE_LINE = re.compile(rf"^{_PATH}:(?P<line>\d+)$")
