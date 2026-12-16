"""What one build's reads become: Pass B over the placed target, shadowing, the sites and
mentions with their line text, the caps, the verdict and every edited file's diff, as the
compact `Plan` the cache stores and every page reads. Pure; the app runs it on the rename
pass pool, so a large plan never holds the event loop.

Python, TypeScript and JavaScript are planned: a TypeScript or JavaScript target's names
cross into the files of all three of its grammars (`.ts`, `.tsx`, `.js` and their module
forms), whose scopes `js_scopes` reads.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from server.code.domain.declaration import grammar_for
from server.code.domain.git_blob import blob_sha
from server.code.domain.identifiers import identifier_columns
from server.code.domain.rename.bind import DECL_KINDS, Placement, Unresolved, bind
from server.code.domain.rename.causes import BLOCKING, CAPPED, VERDICT_OF_REFUSAL
from server.code.domain.rename.conflicts import reads_census, shadowing
from server.code.domain.rename.facts import COMPONENT_SUFFIXES, SCRIPT_GRAMMARS, FileFacts
from server.code.domain.rename.index_facts import IndexFacts
from server.code.domain.rename.limits import (
    MAX_EDIT_FILES,
    MAX_EDITS,
    MAX_MENTIONS,
    MAX_UNRESOLVED,
    MENTIONS_MAX_CHARS,
    SITE_TEXT_MAX,
    UNRESOLVED_MAX_CHARS,
)
from server.code.domain.rename.modules import ModuleSet, Resolver
from server.code.domain.rename.patch import apply_edits, render_file
from server.code.domain.rename.plan import Edit, FilePlan, Plan, TargetInfo
from server.code.domain.units import estimate_tokens

# The grammars whose scopes a plan reads; a target in any other answers language_unsupported.
RENAME_GRAMMARS = frozenset({"python", *SCRIPT_GRAMMARS})
# The index kinds a plan can place a declaration of.
RENAME_KINDS = frozenset(DECL_KINDS)
# Index kinds of a definition whose members are member targets.
OWNER_KINDS = frozenset({"class", "interface", "enum"})
# Per grammar: the grammars its names cross into, and the files of its family the plan
# does not parse (a notebook, a Cython module, a component file whose script imports it).
_FAMILIES: dict[str, frozenset[str]] = {
    "python": frozenset({"python"}),
    **dict.fromkeys(SCRIPT_GRAMMARS, SCRIPT_GRAMMARS),
}
_UNPARSED_SUFFIXES: dict[str, tuple[str, ...]] = {
    "python": (".ipynb", ".pyx"),
    **dict.fromkeys(SCRIPT_GRAMMARS, COMPONENT_SUFFIXES),
}

Site = tuple[str, str]  # ("path:line:text", cause)


def file_kind(path: str, grammar: str) -> str:
    """What a candidate is to a plan of a `grammar` target: `code` it parses, a file of
    its family it does not parse (`unsupported`), or `text`, which only mentions it."""
    if path.endswith(_UNPARSED_SUFFIXES.get(grammar, ())):
        return "unsupported"
    return "code" if grammar_for(path) in _FAMILIES.get(grammar, ()) else "text"


def refusal(cause: str, as_of: str, target: TargetInfo | None) -> Plan:
    """A plan that refuses with `cause`: one unresolved entry at the definition, so the
    reply's next steps hold the cause's step."""
    site = () if target is None else ((f"{target.site}:", cause),)
    return Plan(
        verdict=VERDICT_OF_REFUSAL[cause],
        causes=(cause,),
        as_of=as_of,
        target=target,
        unresolved=site,
        unresolved_count=len(site),
    )


def capped(causes: Iterable[str], as_of: str, target: TargetInfo) -> Plan:
    """A plan over a cap before any file was read: no diff, and the causes say which."""
    return Plan(verdict="capped", causes=tuple(dict.fromkeys(causes)), as_of=as_of, target=target)


def unparsed_definition(files: Iterable[str], as_of: str, target: TargetInfo) -> Plan:
    """A plan whose definition files were not parsed in time: their sites, no diff."""
    unresolved = tuple((f"{path}:0:", "parse_deadline") for path in sorted(files))
    return Plan(
        verdict="review_unresolved",
        causes=("parse_deadline",),
        as_of=as_of,
        target=target,
        unresolved=unresolved,
        unresolved_count=len(unresolved),
    )


@dataclass(frozen=True, slots=True)
class Reads:
    """What a build read for one plan at `as_of` of a `grammar` target."""

    as_of: str
    grammar: str
    target: TargetInfo
    place: Placement
    ix: IndexFacts
    facts: Mapping[str, FileFacts]  # the parsed code candidates and the followed files
    candidates: frozenset[str]  # the code candidates of `facts`, which Pass B classifies
    states: Mapping[str, str]  # path -> 'changed' | 'index_stale'
    modules: ModuleSet
    resolve: Resolver  # the resolver `modules` was built with
    sources: Mapping[str, tuple[str, bytes]]  # every file read -> (blob id, content)
    texts: Mapping[str, bytes]  # other files that hold the name: their lines are mentions
    # family files the plan does not read as code -> (cause, content): one site each, at
    # the first occurrence, or line 0 when unread (`outside_index`, `unsupported_file`,
    # and `star_import` for a star importer of the module set the build did not parse)
    unparsed: Mapping[str, tuple[str, bytes]]
    # files outside the index its denylist refuses -> (reason, content): mentions
    denied: Mapping[str, tuple[str, bytes]]
    late: tuple[str, ...]  # files not parsed by the deadline: a `parse_deadline` site each
    # plan causes the build met: scope_only for a TypeScript or JavaScript target,
    # candidates_from_index, mentions_capped, and edges_capped for an include-edge read of
    # the module set's importers cut at its bound
    causes: tuple[str, ...]


def plan_from_facts(r: Reads) -> Plan:
    """The plan of `r`, in the verdict order: capped, shadowing, complete, then
    review_unresolved. ValueError when an edit does not cover the old name in its file:
    the facts and the blob disagree, and nothing of this build may be kept."""
    t = replace(r.target, scope=r.place.scope)
    ix = _with_external_bases(r.ix, r.facts, r.place)
    sites = bind(
        r.place,
        ix,
        r.facts,
        r.candidates,
        r.states,
        r.modules,
        r.resolve,
        t.new_name,
        unread=_unread(r, t.old_name),
    )
    lines = _Lines(r)
    unresolved = [(lines.site(u.path, u.line), u.cause) for u in sites.unresolved]
    mentions = _mentions(r, sites.mentions, lines, t.old_name)
    listed = _prefix(mentions[:MAX_MENTIONS], MENTIONS_MAX_CHARS, _string_chars)
    kept, over = _kept_unresolved(unresolved)
    edits_count = sum(len(e) for e in sites.edits.values())
    census = reads_census(r.place, r.facts, r.modules, sites.targets)
    causes = [*r.causes, *(c for c in ix.causes if census or c != "new_name_too_common")]
    causes += ["mentions_capped"] if len(listed) < len(mentions) else []
    causes += ["files_capped"] if len(sites.edits) > MAX_EDIT_FILES else []
    causes += ["edits_capped"] if edits_count > MAX_EDITS else []
    causes += ["unresolved_capped"] if over else []
    plan = Plan(
        verdict="capped",
        causes=_with_sites(causes, unresolved),
        as_of=r.as_of,
        target=t,
        unresolved=tuple(kept),
        unresolved_count=len(unresolved),
        mentions=tuple(listed),
        mentions_count=len(mentions),
        edits_count=edits_count,
    )
    if CAPPED.intersection(causes):
        return plan
    if conflicts := shadowing(sites, r.facts, ix, r.place, t.new_name, r.modules, r.resolve):
        found_at = [(lines.site(path, line), "shadowing") for path, line in conflicts]
        return replace(
            plan,
            verdict="shadowing",
            causes=_with_sites(causes, found_at),
            unresolved=tuple(found_at),
            unresolved_count=len(found_at),
        )
    files = tuple(
        _file_plan(path, r.sources[path], edits, t.old_name)
        for path, edits in sorted(sites.edits.items())
    )
    done = not unresolved and not BLOCKING.intersection(causes)
    return replace(plan, verdict="complete" if done else "review_unresolved", files=files)


def _with_sites(causes: Iterable[str], sites: Iterable[Site]) -> tuple[str, ...]:
    """The plan causes, then each site cause in the order the sites list them."""
    return tuple(dict.fromkeys([*causes, *(cause for _, cause in sites)]))


def _file_plan(path: str, source: tuple[str, bytes], edits: Sequence[Edit], old: str) -> FilePlan:
    oid, data = source
    new_blob = blob_sha(apply_edits(data, edits, old=old, path=path))
    text = render_file(path, data, edits, oid, new_blob, old=old)
    row = {"path": path, "old_blob": oid, "new_blob": new_blob, "edits": len(edits)}
    return FilePlan(
        path=path,
        old_blob=oid,
        new_blob=new_blob,
        edits=tuple(edits),
        diff_tokens=estimate_tokens(text, path),
        # its share of the reply's joined `diff` string, and its `files` row
        diff_chars=_string_chars(text) - 4 + _string_chars(row),
    )


def _string_chars(value: object) -> int:
    """What `value` adds to a serialized reply list: its JSON and a separator."""
    return len(json.dumps(value)) + 2


def _site_chars(site: Site) -> int:
    return _string_chars({"site": site[0], "cause": site[1]})


def _prefix[T](items: Sequence[T], budget: int, cost: Callable[[T], int]) -> list[T]:
    """The longest prefix of `items` whose serialized list stays within `budget`."""
    size = 2  # the brackets
    for n, item in enumerate(items):
        size += cost(item)
        if size > budget:
            return list(items[:n])
    return list(items)


def _kept_unresolved(unresolved: list[Site]) -> tuple[list[Site], bool]:
    """(the sites a plan keeps, whether the list is over a cap): more than MAX_UNRESOLVED
    sites, or a list longer than UNRESOLVED_MAX_CHARS serialized. Page 1 lists every site
    and keeps room for a diff, or the plan is capped."""
    kept = _prefix(unresolved[:MAX_UNRESOLVED], UNRESOLVED_MAX_CHARS, _site_chars)
    return kept, len(kept) < len(unresolved)


def _with_external_bases(
    ix: IndexFacts, facts: Mapping[str, FileFacts], place: Placement
) -> IndexFacts:
    """`ix` with the owner's bases as written that no inherits edge reaches: a base the
    index does not hold may define the member too. Type arguments are dropped, so
    `Generic[T]` is the allowlisted `Generic`."""
    if ix.family is None:
        return ix
    known = {d.name for d in ix.family.bases}
    written = (
        base.partition("[")[0].strip()
        for path, scope in sorted(place.owner_scopes)
        for base in facts[path].scopes[scope].bases
    )
    external = tuple(dict.fromkeys(b for b in written if b.rpartition(".")[2] not in known))
    return replace(ix, family=replace(ix.family, external_bases=external))


def _scan(data: bytes, old: str, grammar: str) -> list[int]:
    """The lines where `old` stands as a whole word; none in a file that is no UTF-8."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return []
    return sorted({line for line, _ in identifier_columns(text, old, grammar)})


def _unread(r: Reads, old: str) -> list[Unresolved]:
    """A whole-file site of each file the build could not parse, for `bind` to keep or
    drop: each late one, and each file of `unparsed`, at its first occurrence."""
    out = [Unresolved(path, 0, "parse_deadline") for path in r.late]
    for path, (cause, data) in r.unparsed.items():
        lines = _scan(data, old, r.grammar)
        out.append(Unresolved(path, lines[0] if lines else 0, cause))
    return out


def _mentions(r: Reads, parsed: Iterable[tuple[str, int]], lines: _Lines, old: str) -> list[str]:
    """Every mention, by (path, line): the parsed files' strings and comments, each line
    of another file that names it, and each line of a file the denylist keeps out of the
    index, with its reason."""
    found = {(path, line, "") for path, line in parsed}
    for path, data in r.texts.items():
        found.update((path, line, "") for line in _scan(data, old, r.grammar))
    for path, (reason, data) in r.denied.items():
        why = f" (not indexed: {reason})"
        found.update((path, line, why) for line in _scan(data, old, r.grammar))
    return [lines.site(path, line) + why for path, line, why in sorted(found)]


class _Lines:
    """`path:line:text` of a site: the line at as_of, stripped and cut to SITE_TEXT_MAX."""

    def __init__(self, r: Reads) -> None:
        self._data: dict[str, bytes] = {p: data for p, (_, data) in r.sources.items()}
        self._data.update(r.texts)
        self._data.update((p, data) for p, (_, data) in r.unparsed.items())
        self._data.update((p, data) for p, (_, data) in r.denied.items())
        self._split: dict[str, list[bytes]] = {}

    def site(self, path: str, line: int) -> str:
        if line <= 0 or path not in self._data:
            return f"{path}:{max(line, 0)}:"
        if (split := self._split.get(path)) is None:
            split = self._split[path] = self._data[path].split(b"\n")
        raw = split[line - 1] if line <= len(split) else b""
        text = raw.strip().decode("utf-8", "replace")
        if len(text) > SITE_TEXT_MAX:
            text = text[:SITE_TEXT_MAX] + "…"
        return f"{path}:{line}:{text}"


def render_page(files: Sequence[FilePlan], blobs: Mapping[str, bytes], old: str) -> list[str]:
    """Each file's diff from its old content (`blobs`, by blob id). ValueError when a blob
    is missing or its edited content is not the plan's new blob: the mirror or the cached
    plan is corrupt."""
    out = []
    for f in files:
        if (data := blobs.get(f.old_blob)) is None:
            raise ValueError(f"{f.path}: blob {f.old_blob} is not on the mirror")
        if blob_sha(apply_edits(data, f.edits, old=old, path=f.path)) != f.new_blob:
            raise ValueError(f"{f.path}: the edited content is not blob {f.new_blob}")
        out.append(render_file(f.path, data, f.edits, f.old_blob, f.new_blob, old=old))
    return out
