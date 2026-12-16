"""One rename plan at one indexed commit: the target the call names, the cheap refusals,
then the candidate files at `as_of` on the mirror, their blobs and states, Pass A, the
module sets with the files they follow, the files that only mention it, and the pure
pass that makes the plan.

The mirror at `as_of` is the only complete text: chunks are not byte-complete per file,
and no table stores columns. The index answers what the parse cross-checks against.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
import time
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from server.code.app.index import gitrepo
from server.code.app.index.bootstrap import holds
from server.code.app.index.denylist import load_denylist
from server.code.app.index.ingest_resolve import layout_manifests
from server.code.app.index.mirrors import history_dir
from server.code.app.index.untrusted_files import PACKAGE_JSON_MAX_BYTES
from server.code.app.rename import index_reads, parse_pool
from server.code.app.rename.parse_pool import ParseItem
from server.code.app.spans import code_span, span_attrs
from server.code.app.symbol.resolve import (
    _parse_location,
    _resolve_symbols,
    lent_definitions,
    owning,
)
from server.code.domain import declaration
from server.code.domain.extract import py_layouts
from server.code.domain.extract.lang_python import STUB_SCOPE
from server.code.domain.extract.py_layouts import Layout
from server.code.domain.identifiers import invalid_reason, is_valid_identifier
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.rename import assemble
from server.code.domain.rename.assemble import OWNER_KINDS, RENAME_GRAMMARS, RENAME_KINDS, Reads
from server.code.domain.rename.bind import Placement, place
from server.code.domain.rename.facts import (
    COMPONENT_SUFFIXES,
    SCRIPT_GRAMMARS,
    FileFacts,
    failed_facts,
    is_script,
)
from server.code.domain.rename.index_facts import Def, IndexFacts
from server.code.domain.rename.limits import (
    BUILD_DEADLINE_S,
    MAX_CANDIDATE_FILES,
    MAX_CANDIDATES,
    MAX_FOLLOW,
    MAX_GREP_PATHS,
    MAX_MANIFEST_BYTES,
    MAX_MENTION_FILES,
    MAX_READ_BYTES,
    MODULE_ROUNDS,
    PARSE_WINDOW_S,
)
from server.code.domain.rename.modules import ModuleSet, Resolver, module_set, resolver
from server.code.domain.rename.plan import Plan, TargetInfo
from server.code.store.index import CodeRepo
from server.core.errors import LoomServerError, NotFoundError, OverloadedError
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)

_FALLBACK_SCAN_S = 1.0  # not a setting: the chunk scan of the index fallback
_FALLBACK_MISSES = 2_000  # declined call sites of the name the fallback reads


class _StarGrep(NamedTuple):
    """What the star grep of a plan's grammar matches: the first line of every star
    import, in the files it reads under each path prefix, in any case, which are every
    file a plan of the grammar parses or keeps as `unsupported` (`assemble.file_kind`).
    One in a comment or a string matches too: it adds a read, or a star_import site past
    MAX_FOLLOW."""

    pattern: str
    files: tuple[str, ...]


# Python: `import *`, or `import \` that a backslash continues onto the star's line; an
# import of names a backslash continues matches too.
_PY_STARS = _StarGrep(r"import[[:space:]]*[*\\]", ("*.py", "*.pyi", "*.pyw", "*.pyx", "*.ipynb"))
# TypeScript and JavaScript: `export *`, a barrel's re-export; `export * as ns`, which binds
# one name, matches too. A namespace import (`import * as m`) binds one name and does not.
_JS_STARS = _StarGrep(
    r"export[[:space:]]*\*",
    ("*.ts", "*.tsx", "*.mts", "*.cts", "*.js", "*.jsx", "*.mjs", "*.cjs")
    + tuple(f"*{suffix}" for suffix in COMPONENT_SUFFIXES),
)
_STAR_GREPS = {"python": _PY_STARS, **dict.fromkeys(SCRIPT_GRAMMARS, _JS_STARS)}
_WILDCARD = re.compile(r"[*?[\\]")  # what a pathspec reads as a wildcard or an escape
# (git dir, as_of, old name, the entry's path prefixes) -> the paths that hold the name
_CANDIDATES: TtlCache[tuple[str, str, str, tuple[str, ...]], tuple[str, ...]] = TtlCache(
    900, name="code.rename_candidates", maxsize=256
)
# (git dir, as_of, the entry's path prefixes, the grep's pattern) -> the files its
# `_StarGrep` matches: no target is in the key, so every plan of a grammar at the commit
# shares one grep
_STARS: TtlCache[tuple[str, str, tuple[str, ...], str], frozenset[str]] = TtlCache(
    900, name="code.rename_stars", maxsize=64
)
# a nested target is named in its own file alone: nothing imports it
_NO_MODULES = ModuleSet(
    paths=frozenset(),
    defs=frozenset(),
    star_paths=frozenset(),
    import_vars=frozenset(),
    aliases=frozenset(),
    reexports=frozenset(),
    unbound_vars=frozenset(),
    unbound_sites=frozenset(),
    lost=frozenset(),
    lost_twins=frozenset(),
    follow=(),
)


@dataclass(frozen=True, slots=True)
class Target:
    """The definition a call names: every row of its qualified name, and what the plan
    knows of it before reading a file."""

    defs: tuple[Def, ...]
    info: TargetInfo
    grammar: str
    owner: Def | None  # a member target's class


@dataclass(slots=True)
class Request:
    repo: CodeRepo
    org: str
    ns: str
    new: str
    changed: frozenset[str]
    started: float  # the request's monotonic start: every attempt shares its deadline


def fold(qualified: str) -> str:
    """`pkg.models.__stub__::Foo` and `pkg.models::Foo` are one definition."""
    module, sep, rest = qualified.partition("::")
    return module.removesuffix(f".{STUB_SCOPE}") + sep + rest


async def resolve_target(req: Request, *, name: str, symbol_id: str) -> Target | Plan:
    """The target a call names, or an `ambiguous` plan with one candidate per definition.
    A `path:line` names the definition whose own line it is. A target with a `.pyi` stub
    is headed by its module's own definition, first in its rows, however the call names
    it, a stub's id or line too: its owner, its family and the plan its key caches are
    those a call by name gets. NotFoundError when nothing resolves."""
    with code_span("rename.resolve"):
        rows = await _target_rows(req, name=name.strip(), symbol_id=symbol_id.strip())
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault(fold(str(row["qualified_name"])), []).append(row)
        if len(groups) > 1:
            return Plan(
                verdict="ambiguous",
                causes=(),
                as_of="",
                target=None,
                candidates=_ambiguous_candidates(groups),
            )
        (key,) = groups
        if all(str(r["qualified_name"]) != key for r in rows):  # named through its stub
            rows = [*rows, *await index_reads.qualified_rows(req.repo, req.org, req.ns, key)]
        defs = tuple(dict.fromkeys(map(index_reads.def_of, rows)))
        head = next((d for d in defs if d.qualified_name == key), defs[0])
        defs = tuple(dict.fromkeys((head, *defs)))
        row = next(r for r in rows if str(r["symbol_id"]) == head.ids[0])
        owner = await _owner(req, head)
    scope = "module" if "::" not in head.parent else "member" if owner else "nested"
    info = TargetInfo(
        symbol_id=head.ids[0],
        qualified_name=head.qualified_name,
        kind=head.kind,
        site=f"{head.path}:{head.start_line}",
        tier=str(row.get("tier") or ""),
        scope=scope,
        old_name=head.name,
        new_name=req.new,
    )
    return Target(defs, info, declaration.grammar_for(head.path) or "", owner)


async def _target_rows(req: Request, *, name: str, symbol_id: str) -> list[dict[str, Any]]:
    if symbol_id:
        rows = await req.repo.symbols_by_ids(req.org, req.ns, [symbol_id])
        if not rows:
            raise NotFoundError(f"symbol not found: {symbol_id}")
        return rows
    if (loc := _parse_location(name)) is not None:
        path, line = loc
        found = owning(
            await lent_definitions(
                req.repo, req.org, req.ns, [path], kinds=tuple(sorted(RENAME_KINDS))
            )
        )
        rows = [r for r in found if int(r.get("start_line") or 0) == line]
        if not rows:
            raise NotFoundError(
                f"no definition starts at {path}:{line}; give the definition's own line or its name"
            )
        return rows
    rows = await _resolve_symbols(req.repo, req.org, req.ns, symbol_id="", name=name)
    if not rows:
        raise NotFoundError(f"symbol not found: {name}")
    return rows


def _ambiguous_candidates(
    groups: Mapping[str, list[dict[str, Any]]],
) -> tuple[tuple[str, str, str, str], ...]:
    """One candidate per definition, in the resolver's order."""
    return tuple(
        (
            str(row["symbol_id"]),
            f"{row.get('path') or ''}:{int(row.get('start_line') or 0)}",
            str(row["qualified_name"]),
            str(row.get("kind") or ""),
        )
        for row in (rows[0] for rows in groups.values())
    )[:MAX_CANDIDATES]


async def _owner(req: Request, head: Def) -> Def | None:
    """The class a member is defined in, the module's before its stub's, which no class
    inherits from; None for a module or nested definition."""
    if "::" not in head.parent:
        return None
    for parent in dict.fromkeys((fold(head.parent), head.parent)):
        rows = await index_reads.qualified_rows(req.repo, req.org, req.ns, parent)
        defs = map(index_reads.def_of, rows)
        if (owner := next((d for d in defs if d.kind in OWNER_KINDS), None)) is not None:
            return owner
    return None


def cheap_refusal(t: Target) -> str:
    """The refusal a target gets before any file is read, or ''."""
    if t.grammar not in RENAME_GRAMMARS:
        return "language_unsupported"
    if t.info.kind not in RENAME_KINDS or not is_valid_identifier(t.info.old_name, t.grammar):
        return "kind_unsupported"
    if not _parser_loads(t.grammar):
        return "parser_unavailable"
    return invalid_reason(
        t.info.new_name, t.grammar, kind=t.info.kind, old=t.info.old_name, scope=t.info.scope
    )


def _parser_loads(grammar: str) -> bool:
    """Whether tree-sitter and the grammar's package load: `parser_for` imports both."""
    try:
        declaration.parser_for(grammar)
    except (ImportError, OSError, ValueError):
        return False
    return True


@dataclass(slots=True)
class _Build:
    """One build's reads as they arrive."""

    req: Request
    t: Target
    head: str
    git_dir: str
    cfg: Any
    ix: IndexFacts | None = None
    includes: dict[str, frozenset[str]] = field(default_factory=dict)
    live: frozenset[str] = frozenset()  # the paths the index holds
    layout: Layout | None = None
    family_files: frozenset[str] = frozenset()  # the files of a member target's subclasses
    family_names: tuple[str, ...] = ()  # the names of its family's classes
    # a nested target's code candidates besides its definition files: mentions at most
    mention_only: frozenset[str] = frozenset()
    meta: dict[str, tuple[str, int]] = field(default_factory=dict)  # candidate -> (blob, size)
    facts: dict[str, FileFacts] = field(default_factory=dict)
    sources: dict[str, tuple[str, bytes]] = field(default_factory=dict)
    read_bytes: int = 0
    followed: int = 0  # files `_follow` read, at most MAX_FOLLOW
    parse_deadline: float = 0.0  # set when the first parse starts
    late: list[str] = field(default_factory=list)
    causes: list[str] = field(default_factory=list)
    # the module-set files whose importers were read, and each importer the build had not
    # read when it found it -> whether its text at as_of holds a star import
    importers_of: set[str] = field(default_factory=set)
    importers: dict[str, bool] = field(default_factory=dict)
    stars_cut: bool = False  # the star grep did not finish: this build does not run it again

    @property
    def names(self) -> tuple[str, ...]:
        """The names Pass A finds: a member target's owner types its receivers."""
        own = (self.t.owner.name,) if self.t.owner is not None else ()
        return (self.t.info.old_name, self.req.new, *own)

    def names_for(self, path: str, more: Iterable[str] = ()) -> tuple[str, ...]:
        """The names Pass A finds in `path`: `names`, the family's classes in a file of a
        subclass, whose bases `bind` reads, `more`, and those its facts already hold."""
        family = self.family_names if path in self.family_files else ()
        held = self.facts[path].names if path in self.facts else ()
        return tuple(dict.fromkeys((*self.names, *family, *more, *held)))

    def roots(self) -> dict[str, tuple[str, ...]]:
        """path -> the roots its absolute imports may start from, for each file read."""
        layout = self.layout
        return {p: layout.roots_for(p) for p in self.facts} if layout is not None else {}

    def index(self) -> IndexFacts:
        assert self.ix is not None
        return replace(self.ix, includes=dict(self.includes), roots=self.roots(), indexed=self.live)

    def stars(self) -> list[str]:
        """The importers of the module set the build had not read whose text holds a star
        import (`_star_importers`)."""
        return sorted(p for p, star in self.importers.items() if star)


async def build(req: Request, t: Target, head: str) -> tuple[Plan, dict[str, bytes]]:
    """The plan of `t` at `head`, and the old content of every file it read, by blob id.
    A plan a later call may answer otherwise (no mirror yet, a parse past the deadline)
    is served and not kept (`degradations.unkeepable`)."""
    cfg = repo_for_namespace(req.org, req.ns)
    git_dir, _why = await history_dir(cfg, clone=False)
    if not git_dir or not await holds(cfg, head):
        degradations.unkeepable()
        return assemble.refusal("mirror_behind" if git_dir else "no_mirror", head, t.info), {}
    b = _Build(req, t, head, git_dir, cfg)
    if is_script(t.grammar):  # scope rules bind it, no type checker: never complete
        b.causes.append("scope_only")
    plan = await _plan(b)
    return plan, {oid: data for oid, data in b.sources.values()}


async def _plan(b: _Build) -> Plan:
    live = asyncio.create_task(_live(b))
    try:
        return await _planned(b, live)
    finally:
        live.cancel()  # a refusal before the binding leaves it unread
        # retrieve how it ended, so an error it raised is not logged as never retrieved
        await asyncio.gather(live, return_exceptions=True)


async def _planned(b: _Build, live: asyncio.Task[tuple[frozenset[str], Layout | None]]) -> Plan:
    info = b.t.info
    wave1 = asyncio.create_task(_index_wave1(b))
    try:
        found, from_index = await _candidates_at(b, wave1)
    finally:
        b.ix = await wave1
    if (family := b.ix.family) is not None:
        b.family_files = frozenset(d.path for d in family.subclasses)
        b.family_names = tuple(dict.fromkeys(d.name for d in (family.owner, *family.subclasses)))
    if from_index:
        b.causes.append("candidates_from_index")
    if (kinds := _kinds(b, found)) is None:
        return assemble.capped(["candidates_capped"], b.head, info)
    code, mention_only, unsupported, text = kinds
    states = await _file_states(b, code, mention_only, [*unsupported, *text])
    if states is None:
        return assemble.capped(["bytes_capped"], b.head, info)
    parsed = (*code, *mention_only)
    await _parse(b, {p: b.names_for(p) for p in parsed if p in b.sources and p not in b.facts})
    await _follow(b, [(p, ()) for p in sorted(b.family_files)])  # every subclass's bases
    b.live, b.layout = await live
    # `late` keeps a path whose first parse missed the window. A later parse of that
    # file, a subclass defined beside the member, can fill `facts` from the cache.
    if late_defs := ({d.path for d in b.index().target} & set(b.late)) - set(b.facts):
        return assemble.unparsed_definition(late_defs, b.head, info)
    placed = place(b.index(), b.facts)
    # A nested target's other files were read for mentions alone, and no class family for
    # it: a parse that places it in a class is no placement this build can plan.
    if placed is None or (info.scope == "nested" and placed.scope != "nested"):
        return assemble.refusal("definition_not_placed", b.head, info)
    modules, resolve = await _modules(b, placed)
    texts, notebooks = await _read_last(b, unsupported, text)
    late = tuple(p for p in b.late if p not in b.facts)
    if b.mention_only.intersection(late):
        b.causes.append("mentions_capped")
    reads = Reads(
        as_of=b.head,
        grammar=b.t.grammar,
        target=info,
        place=placed,
        ix=b.index(),
        facts=b.facts,
        candidates=frozenset(p for p in parsed if p in b.facts),
        states=states.states,
        modules=modules,
        resolve=resolve,
        sources=dict(b.sources),
        texts=texts,
        unparsed=states.unparsed | notebooks | _unchecked(b, late),
        denied=states.denied,
        late=late,
        causes=tuple(b.causes),
    )
    with code_span("rename.bind") as span:
        try:
            plan = await parse_pool.run(assemble.plan_from_facts, reads)
        except ValueError as e:  # an edit does not cover the old name: facts and blob disagree
            logger.warning("rename plan of %s at %s: %s", info.site, b.head, e)
            raise LoomServerError(
                "the rename plan's edits do not match the files at as_of"
            ) from None
        span_attrs(
            span,
            edits=plan.edits_count,
            unresolved=plan.unresolved_count,
            mentions=plan.mentions_count,
        )
    return plan


async def _no_family() -> None:
    return None


async def _index_wave1(b: _Build) -> IndexFacts:
    """The other definitions of both names, the edges into the old name's, and a member
    target's family. The target is every row of its qualified name, a stub's included,
    however the call named it. A new-name census cut at MAX_SAME_NAME_DEFS is
    `new_name_too_common`, which a member or fixture target's plan keeps: its shadowing
    check finds a member of the family or a fixture of the new name in a file that does
    not hold the old name only through it. So does a module target's with a JavaScript
    barrel, whose other `export *` may reach a module defining the new name. The parse
    decides the target's scope and the module set, so `assemble.plan_from_facts` drops
    the cause for any other (`conflicts.reads_census`)."""
    req, t = b.req, b.t
    with code_span("rename.index"):
        (same, too_common), (new_defs, new_too_common) = await asyncio.gather(
            index_reads.defs_named(req.repo, req.org, req.ns, t.info.old_name),
            index_reads.defs_named(req.repo, req.org, req.ns, req.new),
        )
        key = fold(t.info.qualified_name)
        target = tuple(
            dict.fromkeys([*t.defs, *(d for d in same if fold(d.qualified_name) == key)])
        )
        (edges, causes), family = await asyncio.gather(
            index_reads.use_edges(req.repo, req.org, req.ns, target, same, too_common=too_common),
            index_reads.family(req.repo, req.org, req.ns, t.owner, target, same)
            if t.owner is not None
            else _no_family(),
        )
    return IndexFacts(
        target=target,
        same_name=same,
        new_name_defs=new_defs,
        edges_at=edges,
        includes={},
        roots={},
        indexed=frozenset(),
        scip_stale=frozenset(),
        family=family,
        causes=causes + ("new_name_too_common",) * new_too_common,
    )


async def _live(b: _Build) -> tuple[frozenset[str], Layout | None]:
    """The paths the index holds live, and the import roots the manifests and conftest
    files among them declare, read as the ingest reads them for its import ladder: the
    manifests' text from the mirror at as_of (`py_layouts`). No layout when the mirror
    does not answer: an import through a declared root is then unresolved, and the plan
    is not kept. A TypeScript or JavaScript plan resolves its imports against include
    edges and live paths alone, and reads no manifest."""
    req = b.req
    live = frozenset(await req.repo.live_path_set(req.org, req.ns))
    if is_script(b.t.grammar):
        return live, None
    manifests = layout_manifests(live)
    with code_span("rename.layout"):
        try:
            meta = await gitrepo.blob_meta_at(b.git_dir, b.head, manifests)
            # the shallow ones first, as the layout ranks them
            oids = _fitting(meta, manifests, MAX_MANIFEST_BYTES, PACKAGE_JSON_MAX_BYTES)
            blobs = await gitrepo.read_blobs(
                b.git_dir,
                list(oids.values()),
                max_bytes_each=PACKAGE_JSON_MAX_BYTES,
                max_total=MAX_MANIFEST_BYTES,
            )
        except gitrepo.GitError as e:  # a timeout or a failed run
            degradations.partial("git_mirror", "rename_layout_unread", e)
            return live, None
    texts = {
        p: data.decode("utf-8", "replace")
        for p, o in oids.items()
        if (data := blobs.get(o)) is not None
    }
    return live, await parse_pool.run(py_layouts.layout_from_texts, texts, live)


async def _candidates_at(b: _Build, wave1: asyncio.Task[IndexFacts]) -> tuple[list[str], bool]:
    """(the paths at as_of that hold the old name as a whole word, whether the index chose
    them): `git grep -l -w` on the mirror, cached per commit, else the index's chunks,
    edges and declined calls when the search fails or runs out of time."""
    old = b.t.info.old_name
    key = (b.git_dir, b.head, old, b.cfg.path_prefixes)
    with code_span("rename.grep") as span:
        if (hit := _CANDIDATES.get(key)) is not None:
            span_attrs(span, candidates=len(hit), fallback=False)
            return list(hit), False
        # an entry without prefixes is the whole tree, which git spells `.`
        pathspecs = tuple(p or "." for p in b.cfg.path_prefixes) or (".",)
        # what the build deadline leaves before the parse window; the index fallback
        # answers a slower search
        left = b.req.started + BUILD_DEADLINE_S - PARSE_WINDOW_S - time.monotonic()
        try:
            paths = await gitrepo.grep_paths(
                b.git_dir,
                b.head,
                old,
                pathspecs,
                limit=MAX_GREP_PATHS + 1,
                timeout_s=max(0.1, left),
                literal_paths=True,
                word=True,
            )
        except gitrepo.GitError as e:  # a timeout, an argument list too long, a failed run
            degradations.partial("git_mirror", "rename_grep_timed_out", e)
            paths = await _from_index(b, await wave1)
            span_attrs(span, candidates=len(paths), fallback=True)
            return paths, True
        _CANDIDATES.put(key, tuple(paths))
        span_attrs(span, candidates=len(paths), fallback=False)
        return paths, False


async def _from_index(b: _Build, ix: IndexFacts) -> list[str]:
    req, old = b.req, b.t.info.old_name
    (rows, _total), misses = await asyncio.gather(
        req.repo.grep_files(
            req.org,
            req.ns,
            old,
            regex=False,
            case_sensitive=True,
            limit=MAX_CANDIDATE_FILES + 1,
            max_execution_s=_FALLBACK_SCAN_S,
        ),
        req.repo.live_call_misses_for_names(req.org, req.ns, [old], limit=_FALLBACK_MISSES),
    )
    ids = ix.target_ids()
    edged = (path for (path, _), hits in ix.edges_at.items() if any(h.to_id in ids for h in hits))
    found = {str(r["path"]) for r in (*rows, *misses)} | set(edged) | {d.path for d in ix.target}
    return sorted(found)


type _Kinds = tuple[list[str], list[str], list[str], list[str]]


def _kinds(b: _Build, found: list[str]) -> _Kinds | None:
    """(code, mention-only code, unsupported, text) candidates; None over a cap. A nested
    target is named in its definition files alone (`_Plan.can_name` in `bind`): they
    meet the caps and are read even when the search stopped before them, its other code
    candidates give mentions at most, within the files the definition files leave of
    MAX_CANDIDATE_FILES, and a file the plan does not parse gives it no site, so none is
    read. Text files are read from the first MAX_MENTION_FILES. A file past a cap that
    gives mentions at most is `mentions_capped`."""
    assert b.ix is not None
    nested = b.t.info.scope == "nested"
    defs = {d.path for d in b.ix.target} if nested else set()
    kinds: dict[str, list[str]] = {"code": [], "unsupported": [], "text": []}
    for path in sorted({*found, *defs}):
        kinds[assemble.file_kind(path, b.t.grammar)].append(path)
    code, unsupported, text = kinds["code"], kinds["unsupported"], kinds["text"]
    mention_only: list[str] = []
    if nested:
        code, mention_only = [p for p in code if p in defs], [p for p in code if p not in defs]
        b.mention_only = frozenset(mention_only)
        unsupported = []
    if len(code) > MAX_CANDIDATE_FILES or (len(found) > MAX_GREP_PATHS and not nested):
        return None
    room = MAX_CANDIDATE_FILES - len(code)
    if len(found) > MAX_GREP_PATHS or len(mention_only) > room or len(text) > MAX_MENTION_FILES:
        b.causes.append("mentions_capped")
    return code, mention_only[:room], unsupported, text[:MAX_MENTION_FILES]


def _fitting(
    meta: Mapping[str, tuple[str, int]], paths: Iterable[str], budget: int, each: int
) -> dict[str, str]:
    """path -> blob id of each of `paths` that holds a blob, in order, whose size is
    within `each` and what the ones before it leave of `budget`."""
    out: dict[str, str] = {}
    for path in paths:
        if path in meta and (size := meta[path][1]) <= min(budget, each):
            out[path] = meta[path][0]
            budget -= size
    return out


@dataclass(frozen=True, slots=True)
class _States:
    states: dict[str, str]  # code candidate -> 'changed' | 'index_stale'
    unparsed: dict[str, tuple[str, bytes]]  # code candidates outside the index
    denied: dict[str, tuple[str, bytes]]  # those its denylist refuses: mentions


async def _file_states(
    b: _Build, code: list[str], mention_only: list[str], later: list[str]
) -> _States | None:
    """Each code candidate's blob at as_of and its state, its content read; None when
    `code` holds more than MAX_READ_BYTES. `mention_only` is read within what `code`
    leaves and the index's size limit, and one left unread is `mentions_capped`. A file
    with no blob at as_of is dropped; a code file over the size limit is a failed file
    before any other state, so a path the caller changed is not read either. A file that
    is no UTF-8 is a failed file; one the index does not hold is outside it, or a mention
    when its denylist refuses it, and a `mention_only` one is parsed for its mentions as
    the others are.
    The blobs of `later`, the text and unsupported candidates, are only looked up here
    (`_read_last`)."""
    req = b.req
    paths = [*code, *mention_only]
    with code_span("rename.meta"):
        b.meta, rows, stale, includes = await asyncio.gather(
            _meta(b, [*paths, *later]),
            req.repo.file_rows_for_paths(req.org, req.ns, paths),
            req.repo.scip_stale_paths(req.org, req.ns, paths),
            index_reads.includes(req.repo, req.org, req.ns, paths),
        )
    meta = b.meta
    b.includes.update(includes)
    assert b.ix is not None
    b.ix = replace(b.ix, scip_stale=frozenset(stale))
    states: dict[str, str] = {}
    outside: list[str] = []
    wanted: list[str] = []
    for path in paths:
        if path not in meta:
            continue
        oid, size = meta[path]
        if size > settings.code_ingest_max_file_bytes:
            if path in b.mention_only:  # it gives mentions at most
                b.causes.append("mentions_capped")
            else:
                b.facts[path] = failed_facts(path, oid, b.t.grammar, b.names, "too_large")
            continue
        if path in req.changed:
            states[path] = "changed"
        elif path not in rows:
            outside.append(path)
        elif rows[path]["blob_sha"] != oid:
            states[path] = "index_stale"
        wanted.append(path)
    needed = [p for p in wanted if p not in b.mention_only]
    left = MAX_READ_BYTES - sum(meta[p][1] for p in needed)
    if left < 0:
        return None
    oids = {p: meta[p][0] for p in needed}
    each = settings.code_ingest_max_file_bytes
    oids |= _fitting(meta, [p for p in wanted if p in b.mention_only], left, each)
    if len(oids) < len(wanted):  # a file that gives mentions at most
        b.causes.append("mentions_capped")
    blobs = await _read(b, oids)
    denylist = await load_denylist(b.cfg, b.head, gitrepo.show_file) if outside else None
    unparsed: dict[str, tuple[str, bytes]] = {}
    denied: dict[str, tuple[str, bytes]] = {}
    for path in outside:
        data = blobs.get(path, b"")
        reason = denylist.refusal(path, data) if denylist and path in blobs else ""
        if reason:
            denied[path] = (reason, data)
        elif path not in b.mention_only:
            unparsed[path] = ("outside_index", data)
    for path in paths:
        if path in blobs and path not in unparsed and path not in denied:
            _take_code(b, path, meta[path][0], blobs[path])
    return _States(states, unparsed, denied)


async def _read_last(
    b: _Build, unsupported: list[str], text: list[str]
) -> tuple[dict[str, bytes], dict[str, tuple[str, bytes]]]:
    """(each text candidate's content, each unsupported one's `unsupported_file` entry),
    read after every code read, within the size limit and what those leave of
    MAX_READ_BYTES: a mention never takes the bytes a code read needs. An unread text
    file is `mentions_capped`, an unread unsupported one its site at line 0."""
    budget = MAX_READ_BYTES - b.read_bytes
    each = settings.code_ingest_max_file_bytes
    blobs = await _read(b, _fitting(b.meta, [*unsupported, *text], budget, each))
    if any(p in b.meta and p not in blobs for p in text):
        b.causes.append("mentions_capped")
    texts = {p: blobs[p] for p in text if p in blobs}
    return texts, {p: ("unsupported_file", blobs.get(p, b"")) for p in unsupported if p in b.meta}


def _take_code(b: _Build, path: str, oid: str, data: bytes) -> None:
    """A code candidate's content, or its failed facts when it is no UTF-8 text."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        b.facts[path] = failed_facts(path, oid, b.t.grammar, b.names, "not_utf8")
        return
    b.sources[path] = (oid, data)


@contextmanager
def mirror_in_time() -> Iterator[None]:
    """A mirror read a plan cannot do without: one that fails or runs out of time answers
    503, noted as a partial read."""
    try:
        yield
    except gitrepo.GitError as e:  # GitTimedOut included
        degradations.partial("git_mirror", "rename_read_timed_out", e)
        raise OverloadedError("this host's mirror did not answer in time; retry shortly") from None


async def _meta(b: _Build, paths: Collection[str]) -> dict[str, tuple[str, int]]:
    """path -> (blob id, size) at as_of of each of `paths` that holds a blob there."""
    with mirror_in_time():
        return await gitrepo.blob_meta_at(b.git_dir, b.head, paths)


async def _read(b: _Build, oids: Mapping[str, str]) -> dict[str, bytes]:
    """path -> content of each blob of `oids` (path -> blob id), within MAX_READ_BYTES of
    the build."""
    with code_span("rename.read"), mirror_in_time():
        # each caller keeps its reads within MAX_READ_BYTES
        got = await gitrepo.read_blobs(
            b.git_dir, list(oids.values()), max_bytes_each=MAX_READ_BYTES, max_total=MAX_READ_BYTES
        )
    b.read_bytes += sum(len(v) for v in got.values() if v is not None)
    return {path: data for path, oid in oids.items() if (data := got.get(oid)) is not None}


async def _parse(b: _Build, asks: Mapping[str, tuple[str, ...]]) -> None:
    """Pass A over each path of `asks` for its names: the definition files first, then the
    files with an edge into the target, then the rest by path; whatever the parse window
    leaves is late."""
    ix = b.index()
    defs = {d.path for d in ix.target}
    ids = ix.target_ids()
    edged = {path for (path, _), hits in ix.edges_at.items() if any(h.to_id in ids for h in hits)}
    order = sorted(asks, key=lambda p: (p not in defs, p not in edged, p))
    if not b.parse_deadline:
        b.parse_deadline = min(b.req.started + BUILD_DEADLINE_S, time.monotonic() + PARSE_WINDOW_S)
    items = [
        ParseItem(
            p,
            b.sources[p][0],
            declaration.grammar_for(p) or b.t.grammar,
            b.sources[p][1],
            asks[p],
        )
        for p in order
    ]
    with code_span("rename.parse") as span:
        got = await parse_pool.facts_for(items, deadline=b.parse_deadline)
        span_attrs(span, parsed=got.parsed, cached=got.cached, late=len(got.late))
    b.facts.update(got.facts)
    b.late += got.late
    # a later call parses them: this plan is not the one to keep, unless each gives
    # mentions at most, which `mentions_capped` says
    if not b.mention_only.issuperset(got.late):
        degradations.unkeepable()


async def _modules(b: _Build, placed: Placement) -> tuple[ModuleSet, Resolver]:
    """The module set of the old name (a member target: of its owner) and the resolver it
    was built with, reading the files it follows up to MODULE_ROUNDS times; a file still
    asked for after that is followed and not read, so the imports through it are
    unbound. A module target's rounds follow too what its shadowing check reads: the
    files that star-import a file of its set (`_star_importers`), and the modules the
    `export *` lines of a JavaScript barrel or file of the set reach, whether or not the
    index defines the new name there (`module_set(barrels=True)`)."""
    if placed.scope == "nested":
        ix = b.index()
        return _NO_MODULES, resolver(ix.includes, ix.roots, ix.indexed, b.facts)
    member = placed.scope == "member"
    name = placed.owner if member else b.t.info.old_name
    decls = placed.owner_decls if member else placed.decls
    barrels = not member
    followed: set[str] = set()
    with code_span("rename.modules"):
        for _ in range(MODULE_ROUNDS):
            found, resolve = await _module_set(b, name, decls, followed, barrels)
            if not member:
                await _star_importers(b, found.paths)
            skip = followed | {p for p, _ in found.follow}
            code = [
                p
                for p in b.stars()
                if p not in skip and assemble.file_kind(p, b.t.grammar) == "code"
            ]
            # as many as the follow budget leaves; the rest stay unread, `star_import` sites
            room = max(0, MAX_FOLLOW - b.followed - len(found.follow))
            asks = [*found.follow, *((p, ()) for p in code[:room])]
            if not asks:
                return found, resolve
            await _follow(b, asks)
            followed.update(p for p, _ in asks)
        found, resolve = await _module_set(b, name, decls, followed, barrels)
        if found.follow:  # asked for past MODULE_ROUNDS: followed and not read
            found, resolve = await _module_set(
                b, name, decls, followed | {p for p, _ in found.follow}, barrels
            )
        if not member:  # the star importers of files the last round added stay unread
            await _star_importers(b, found.paths)
        return found, resolve


async def _star_importers(b: _Build, paths: Iterable[str]) -> None:
    """Record in `b.importers` each file the build has not read, candidates aside, whose
    include edges reach a file of `paths`, the module set, with whether its text at as_of
    holds a star import (`_star_files`): the shadowing check reads every file that
    star-imports a file of the set, those that never name the old name included
    (`conflicts.shadowing`). An edge read cut at its bound leaves importers unchecked, so
    the plan is `edges_capped`. A notebook is grepped too and never followed
    (`_unchecked`). When the grep does not finish, each importer counts as a star
    importer."""
    new = sorted(set(paths) - b.importers_of)
    if not new:
        return
    b.importers_of.update(new)
    req = b.req
    found, cut = await index_reads.importers(req.repo, req.org, req.ns, new)
    if cut and "edges_capped" not in b.causes:
        b.causes.append("edges_capped")
    # a candidate has its facts or its own site; a notebook (`unsupported`) is grepped too
    unread = sorted(
        p
        for p in found.difference(b.importers, b.facts, b.sources, b.meta)
        if assemble.file_kind(p, b.t.grammar) != "text"
    )
    if not unread:
        return
    with_star = await _star_files(b)
    stars = unread if with_star is None else with_star.intersection(unread)
    b.importers.update(dict.fromkeys(unread, False) | dict.fromkeys(stars, True))


async def _star_files(b: _Build) -> frozenset[str] | None:
    """The files under the entry's path prefixes whose text at as_of holds a star import
    line: one `git grep -E` of the files of the target's grammar (`_StarGrep`) per
    commit, cached for every plan of the grammar at it, in what the build deadline
    leaves. None when it fails or runs out of time: noted, so the plan is not kept,
    cached nowhere, and not run again by this build."""
    grep = _STAR_GREPS[b.t.grammar]
    key = (b.git_dir, b.head, b.cfg.path_prefixes, grep.pattern)
    if (hit := _STARS.get(key)) is not None or b.stars_cut:
        return hit  # None after this build's grep did not finish
    # an entry without prefixes is the whole tree; a prefix is taken as written
    prefixes = [_WILDCARD.sub(r"\\\g<0>", p) for p in b.cfg.path_prefixes or ("",)]
    with code_span("rename.stars"):
        try:
            found = await gitrepo.grep_paths(
                b.git_dir,
                b.head,
                grep.pattern,
                tuple(f":(icase){p}{glob}" for p in prefixes for glob in grep.files),
                limit=sys.maxsize,  # the set answers for any importer
                timeout_s=max(0.1, b.req.started + BUILD_DEADLINE_S - time.monotonic()),
                extended=True,
            )
        except gitrepo.GitError as e:  # a timeout or a failed run
            degradations.partial("git_mirror", "rename_star_grep_cut", e)
            b.stars_cut = True
            return None
    stars = frozenset(found)
    _STARS.put(key, stars)
    return stars


def _unchecked(b: _Build, late: Collection[str]) -> dict[str, tuple[str, bytes]]:
    """A `star_import` site at line 0 of each star importer of the module set the build
    did not parse (`_Build.stars`): a notebook, past MAX_FOLLOW or the read cap, over the
    size limit, not UTF-8, or a parse that failed. The shadowing check did not read what
    it binds or reads under the new name. One parsed late has its `parse_deadline` site."""
    return {
        p: ("star_import", b"")
        for p in b.stars()
        if p not in late and ((ff := b.facts.get(p)) is None or ff.status != "ok")
    }


async def _module_set(
    b: _Build,
    name: str,
    decls: frozenset[tuple[str, int]],
    followed: set[str],
    barrels: bool,
) -> tuple[ModuleSet, Resolver]:
    ix = b.index()
    resolve = resolver(ix.includes, ix.roots, ix.indexed, b.facts)
    found = await parse_pool.run(
        module_set,
        name,
        decls,
        b.facts,
        resolve,
        followed=frozenset(followed),
        indexed=ix.indexed,
        barrels=barrels,
    )
    return found, resolve


async def _follow(b: _Build, follow: Iterable[tuple[str, tuple[str, ...]]]) -> None:
    """Parse each file of `follow` for the names it is asked for (`_Build.names_for`),
    reading the ones not read yet, in the order asked, with their include edges. A build
    reads at most MAX_FOLLOW files here over all its calls; one past that or the read
    cap, or with no blob at as_of, stays unread."""
    asks = dict(follow)
    unread = [p for p in asks if p not in b.sources and p not in b.facts]
    if unread and b.followed < MAX_FOLLOW:
        req = b.req
        meta, includes = await asyncio.gather(
            _meta(b, unread), index_reads.includes(req.repo, req.org, req.ns, unread)
        )
        b.includes.update(includes)
        first = [p for p in unread if p in meta][: MAX_FOLLOW - b.followed]
        budget = MAX_READ_BYTES - b.read_bytes
        wanted = _fitting(meta, first, budget, settings.code_ingest_max_file_bytes)
        b.followed += len(wanted)
        for path, data in (await _read(b, wanted)).items():
            _take_code(b, path, wanted[path], data)
    todo: dict[str, tuple[str, ...]] = {}
    for path, more in asks.items():
        names = b.names_for(path, more)
        ff = b.facts.get(path)
        if path in b.sources and (ff is None or not {*names} <= {*ff.names}):
            todo[path] = names
    if todo:
        await _parse(b, todo)
