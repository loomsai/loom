"""The facts a module's document is drafted from, read from the code index: the scope a
path names and its files, then its symbols, entry points, callers outside it, what it
calls outside it, its tests and the source of its purpose. No model and no decision is
read here; `server.code.domain.draft_doc` holds the pure parts.
"""

from __future__ import annotations

import asyncio
import difflib
from collections import Counter
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any

from server.code.app import fan_in
from server.code.domain import draft_doc as dd
from server.code.domain.index.test_gate import is_test_path
from server.code.store.index import CodeRepo
from server.code.store.index.edges import EDGE_READ_IDS_MAX
from server.code.store.index.symbols import FUNCTION_KINDS
from server.observability import degradations

CALLER_TARGETS_MAX = 200  # not a setting: the public symbols whose callers are read
CALLER_SITES_PER_TARGET = 5  # not a setting: the outside call sites read for each target
CALLEE_TARGETS_READ_MAX = 5_000  # not a setting: one batch's most called targets
CALLEE_SPANS_MAX = 500  # not a setting: the targets one spans read takes
CLOSEST_READ_MAX = 2_000  # not a setting: the names a refusal's suggestions rank
# Parser call edges below this bind a name repository-wide by a guess; a document lists
# what the index knows.
EDGE_CONFIDENCE_MIN = 0.8
# The one README the index splits into section symbols; an RST or plain-text README
# is indexed as text, with no section to take a purpose from.
README = "README.md"

Symbols = Mapping[str, Sequence[Mapping[str, Any]]]


@dataclass(frozen=True, slots=True)
class ScopeFiles:
    scope: dd.Scope
    files: tuple[dict[str, Any], ...]  # files_in_scope rows, by path
    truncated: bool  # the directory held more than FILES_MAX files


async def resolve_scope(repo: CodeRepo, org: str, ns: str, path: str) -> ScopeFiles | None:
    """The scope `path` names at the indexed head: the file at `path`, else the
    directory of the live files under it; None when neither is indexed."""
    rows = await repo.files_in_scope(
        org, ns, prefix=f"{path}/" if path else "", exact=path, limit=dd.FILES_MAX + 1
    )
    if not rows:
        return None
    is_file = bool(path) and rows[0]["path"] == path
    files = rows[:1] if is_file else rows[: dd.FILES_MAX]
    return ScopeFiles(dd.scope_of(path, is_file), tuple(files), len(rows) > dd.FILES_MAX)


async def closest_paths(
    repo: CodeRepo, org: str, ns: str, path: str, *, limit: int = 3
) -> list[str]:
    """For a path the index does not hold: the indexed files and directories at its
    depth most like it, under its longest parent that holds any. Each name is read once,
    however many files sort ahead of it."""
    parts = path.split("/") if path else []
    for i in range(len(parts) - 1, -1, -1):
        parent = "/".join(parts[:i])
        names = await repo.live_paths_at_depth(
            org, ns, f"{parent}/" if parent else "", depth=len(parts), limit=CLOSEST_READ_MAX
        )
        if names:
            return difflib.get_close_matches(path, names, n=limit, cutoff=0.6)
    return []


async def gather(repo: CodeRepo, org: str, ns: str, sf: ScopeFiles, *, commit: str) -> dd.Facts:
    """Every candidate fact of the scope, unverified and uncut, from the index at
    `commit` (the head the caller holds still). A failed read of the callers, the
    callees or the test functions leaves its section unread; any other failed read
    fails the gather, since a draft without it would be wrong, not partial."""
    scope = sf.scope
    paths = [f["path"] for f in sf.files]
    langs = {f["path"]: f["lang"] for f in sf.files}
    symbols, facets, tests = await asyncio.gather(
        repo.live_symbols_for_paths(org, ns, paths, "treesitter"),
        repo.facets_in_scope(
            org, ns, prefix=scope.prefix, exact=scope.exact, kinds=list(dd.KIND_WORDS)
        ),
        repo.test_map_in_scope(org, ns, prefix=scope.prefix, exact=scope.exact),
    )
    public, heading = dd.public_symbols(symbols, langs, is_test=is_test_path)
    stats = await fan_in.stats_for(repo, org, ns, [str(s["symbol_id"]) for s in public])
    calls = {sid: int(r.get("fan_in_nontest") or 0) for sid, r in stats.items()}
    targets = sorted({str(s["symbol_id"]) for s in public}, key=lambda i: (-calls.get(i, 0), i))
    test_paths = list(dict.fromkeys(str(r["test_path"]) for r in tests))
    unread: set[dd.Section] = set()
    callers, callees, first_tests, (purpose, purpose_from) = await asyncio.gather(
        _leg("called_by", unread, _callers(repo, org, ns, targets[:CALLER_TARGETS_MAX], scope)),
        _leg("calls_into", unread, _callees(repo, org, ns, symbols, scope)),
        _leg("tests", unread, _first_tests(repo, org, ns, test_paths[: dd.SECTION_CAPS["tests"]])),
        _purpose(repo, org, ns, scope, langs, symbols),
    )
    facts = [*dd.entry_point_facts(facets), *dd.public_facts(public, calls)]
    if callers is not None:
        facts += dd.called_by_facts(callers, scope)
    if callees is not None:
        sites, spans = callees
        facts += dd.calls_into_facts(sites, spans, scope)
    if first_tests is not None:
        facts += dd.test_facts(tests, first_tests)
    return dd.Facts(
        scope=scope,
        commit=commit[:12],
        files=tuple(sorted((f["path"], f["blob_sha"]) for f in sf.files)),
        facts=tuple(facts),
        public_heading=heading,
        purpose=purpose,
        purpose_from=purpose_from,
        files_truncated=sf.truncated,
        unread=frozenset(unread),
    )


async def _leg[T](section: dd.Section, unread: set[dd.Section], read: Awaitable[T]) -> T | None:
    try:
        return await read
    except Exception as e:  # noqa: BLE001 — one leg's failure leaves its section unread, never the draft
        degradations.partial("code_index", f"{section}_unread", e)
        unread.add(section)
        return None


async def _callers(
    repo: CodeRepo, org: str, ns: str, targets: list[str], scope: dd.Scope
) -> list[dict[str, Any]]:
    """Production call sites from outside the scope into its most called public
    symbols, CALLER_SITES_PER_TARGET a symbol. The statement leaves the scope's own
    sites out before that cut, so they take none of it; the root has no outside."""
    if not scope.path:
        return []
    return await repo.edges_for_symbols(
        org,
        ns,
        targets,
        direction="callers",
        edge_kinds=["calls"],
        limit=CALLER_TARGETS_MAX * CALLER_SITES_PER_TARGET,
        per_match=CALLER_SITES_PER_TARGET,
        production_only=True,
        min_confidence=EDGE_CONFIDENCE_MIN,
        outside=(scope.exact, scope.prefix),
    )


async def _callees(
    repo: CodeRepo, org: str, ns: str, symbols: Symbols, scope: dd.Scope
) -> tuple[Counter[str], dict[str, dict[str, Any]]]:
    """The call sites per target of the scope's functions outside tests, counted in the
    statement, and the spans of the most called definitions they reach outside the
    scope's own symbols. A batch past CALLEE_TARGETS_READ_MAX targets loses its least
    called ones. The root has no outside."""
    if not scope.path:
        return Counter(), {}
    inside = {str(s["symbol_id"]) for rows in symbols.values() for s in rows}
    sources = sorted(
        str(s["symbol_id"])
        for path, rows in symbols.items()
        if not is_test_path(path)
        for s in rows
        if s["kind"] in FUNCTION_KINDS
    )
    sites: Counter[str] = Counter()
    for batch in batched(sources, EDGE_READ_IDS_MAX):
        sites.update(
            await repo.callee_site_counts(
                org,
                ns,
                list(batch),
                min_confidence=EDGE_CONFIDENCE_MIN,
                limit=CALLEE_TARGETS_READ_MAX,
            )
        )
    outside = sorted((t for t in sites if t not in inside), key=lambda t: (-sites[t], t))
    rows = await repo.symbol_spans_by_ids(org, ns, outside[:CALLEE_SPANS_MAX], source_only=True)
    spans: dict[str, dict[str, Any]] = {}
    for r in sorted(rows, key=lambda r: (str(r["path"]), int(r["start_line"] or 0))):
        spans.setdefault(str(r["symbol_id"]), r)
    return sites, spans


async def _first_tests(
    repo: CodeRepo, org: str, ns: str, test_paths: list[str]
) -> dict[str, tuple[int, int]]:
    """A function span of each test file, the earliest the read returns, which its line
    in Tests cites."""
    rows = await repo.functions_for_paths(org, ns, test_paths)
    out: dict[str, tuple[int, int]] = {}
    for r in sorted(rows, key=lambda r: (str(r["path"]), int(r["start_line"] or 0))):
        start = int(r["start_line"] or 0)
        if start > 0:
            out.setdefault(str(r["path"]), (start, max(int(r["end_line"] or 0), start)))
    return out


async def _purpose(
    repo: CodeRepo,
    org: str,
    ns: str,
    scope: dd.Scope,
    langs: Mapping[str, str],
    symbols: Symbols,
) -> tuple[tuple[dd.Fact, ...], dd.PurposeFrom]:
    """The first source that states the module's purpose: a Python package's
    `__init__.py` docstring (a file's own), the package comment of a Go file directly
    in the directory (a subpackage's describes the subpackage), else the first
    paragraph of the directory's `README.md`."""
    if scope.is_dir:
        init = f"{scope.prefix}__init__.py"
        python = [init] if langs.get(init) == "python" else []
        depth = scope.prefix.count("/")
        go = sorted(p for p, lang in langs.items() if lang == "go" and p.count("/") == depth)
        readme = f"{scope.prefix}{README}"
    else:
        python = [scope.path] if langs.get(scope.path) == "python" else []
        go = [scope.path] if langs.get(scope.path) == "go" else []
        readme = ""
    for path in python:
        if facts := dd.docstring_facts(await repo.live_text_for_path(org, ns, path), path):
            return facts, "docstring"
    for path in go:
        for s in symbols.get(path, ()):
            if s["kind"] == "module" and (facts := dd.doc_comment_facts(s)):
                return facts, "docstring"
    sections = [
        s for s in symbols.get(readme, ()) if s["kind"] == "section" and s.get("doc_comment")
    ]
    first = min(sections, key=lambda s: int(s["start_line"] or 0), default=None)
    if first is not None and (facts := dd.doc_comment_facts(first)):
        return facts, "readme"
    return (), "none"
