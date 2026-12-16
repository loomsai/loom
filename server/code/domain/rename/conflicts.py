"""Shadowing: where the new name would change what a name means once the plan's edits
apply. It reads the files that keep edits and the files with a star import of a file of
the module set, with the new name's own occurrences and bindings already in their facts,
and the index's definitions of the new name. A star import from outside the module set
never shadows an edit: `bind.certain` keeps every module-scope binding it may rebind out
of the diff, and the module set holds no file with one. A JavaScript module exports one
binding per name, and its explicit export beats an `export *` of the name: a file of the
set that exports another binding under the new name, or whose `export *` hands one out,
conflicts too, and so does a barrel whose other `export *` does. A JSX tag of the target
renamed to a name that starts with a lowercase letter would name an element by a string,
not the target. Pure."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from server.code.domain.declaration import grammar_for
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.rename.bind import Placement, Sites
from server.code.domain.rename.facts import (
    COMPONENT_SUFFIXES,
    RESOLVED,
    SCRIPT_GRAMMARS,
    Bindings,
    FileFacts,
    Occ,
    Scope,
    Variable,
    chain,
    class_of,
    exports_by_name,
    intrinsic,
    lexical,
    lookup_chain,
    variables_by_scope,
)
from server.code.domain.rename.index_facts import IndexFacts
from server.code.domain.rename.limits import MAX_CONFLICTS
from server.code.domain.rename.modules import ModuleSet, Resolver


def shadowing(
    sites: Sites,
    facts: Mapping[str, FileFacts],
    ix: IndexFacts,
    place: Placement,
    new: str,
    modules: ModuleSet,
    resolve: Resolver,
) -> list[tuple[str, int]]:
    """(path, line) of every conflict, sorted, at most MAX_CONFLICTS: the new name
    already bound where the target binds (declared), bound between an edited reference
    and the target (capture), or read through the target's scope today (reverse
    capture: a rename to `len` would take over `len(...)`); in a JavaScript file of the
    module set that keeps edits, a module-scope binding or an export of the new name
    (`_exported_as`); in a file with a star import of a file of the module set, whether
    or not it keeps edits, a binding or a free read of the new name, which the star
    import would then supply, and in a JavaScript barrel, an export of it
    (`_star_taken`); in such a barrel with another `export *`, or in a JavaScript file of
    the set that keeps edits and has an `export *`, one that reaches a package or a
    module exporting the new name (`_star_walks`, `_other_stars`); for a member target, a
    member of that name in the owner's class family or in another base of one of its
    subclasses; for a fixture target, each fixture of that name in the repository
    (`_fixtures`); and for a new name that starts with a lowercase letter, each JSX tag of
    a target variable in a file that keeps edits (`<Card />`), which would then name an
    element by a string (`facts.intrinsic`). `modules` is the module set `bind` read, and
    `resolve` the resolver it was built with. `facts` must hold every file that
    star-imports a file of the set, those that never name the old name included, parsed
    for the new name: the handler adds them from the index's include edges into the
    set's files."""
    out: set[tuple[str, int]] = set()
    tags = intrinsic(new)
    for path, targets in sites.targets.items():
        ff = facts[path]
        bound = variables_by_scope(ff)
        for vid in targets:
            v = ff.variables[vid]
            out.update((path, line) for line in _declared(ff, bound, v, new))
            out.update((path, line) for line in _captured(ff, bound, v, new))
            out.update((path, line) for line in _reverse(ff, v, new))
        if tags:
            out.update((path, o.line) for o in ff.occs if o.tag and o.var in targets)
        if place.scope == "module" and path in modules.paths and exports_by_name(ff):
            out.update((path, line) for line in _exported_as(ff, new))
    if place.scope == "module":
        for path in modules.star_paths:
            out.update((path, line) for line in _star_taken(facts[path], new))
        for path in _star_walks(facts, modules, sites.targets):
            out.update(_other_stars(path, facts, ix, modules, resolve, new))
    if place.scope == "member":
        out.update(_members(facts, ix, place, new, sites.mixins))
    if place.fixture:
        out.update(_fixtures(ix, facts, new))
    return sorted(out)[:MAX_CONFLICTS]


def _declared(ff: FileFacts, bound: Bindings, v: Variable, new: str) -> list[int]:
    return [ff.occs[w.decls[0]].line for w in bound.get((v.scope, new), ())]


def _captured(ff: FileFacts, bound: Bindings, v: Variable, new: str) -> list[int]:
    """An edited read of `v` that meets a binding of the new name before `v`'s scope."""
    out = []
    for r in ff.occs:
        if r.var != v.id or r.role not in RESOLVED:
            continue
        for s in lookup_chain(ff.scopes, r.scope, ff.grammar):
            if s.id == v.scope:
                break
            if any(lexical(w) for w in bound.get((s.id, new), ())):
                out.append(r.line)
                break
    return out


def _reverse(ff: FileFacts, v: Variable, new: str) -> list[int]:
    """A read of the new name that would reach `v`'s scope first once `v` is renamed,
    through the binding it reads or another it may (`Occ.also`)."""
    out = []
    for q in ff.occs:
        if q.name != new or q.role not in RESOLVED:
            continue
        for var in (q.var, *q.also):
            today = ff.variables[var].scope if var >= 0 else -1
            hit = next(
                (
                    s.id
                    for s in lookup_chain(ff.scopes, q.scope, ff.grammar)
                    if s.id in (today, v.scope)
                ),
                -1,
            )
            if hit == v.scope != today:
                out.append(q.line)
    return out


def _star_taken(ff: FileFacts, new: str) -> list[int]:
    """In a file a star import will supply the new name to: a module-scope binding of the
    new name, which then decides what the file exports under it, and a free read of the
    new name, which the star import would answer. A JavaScript `export *` binds nothing
    in the file, and the file's own exports of the name come before it (`_exported_as`)."""
    if exports_by_name(ff):
        return _exported_as(ff, new)
    free = [q.line for q in ff.occs if q.name == new and q.role in RESOLVED and q.var < 0]
    return _module_bindings(ff, new) + free


def _module_bindings(ff: FileFacts, new: str) -> list[int]:
    """The first line of each module-scope binding of the new name."""
    return [ff.occs[v.decls[0]].line for v in ff.variables if v.scope == 0 and v.name == new]


def _exported_as(ff: FileFacts, new: str) -> list[int]:
    """In a JavaScript module, which exports one binding per name: each module-scope
    binding of the new name, which an `export` may make public, and each export of it."""
    return _module_bindings(ff, new) + [o.line for o in ff.occs if _exports(o, new)]


def _module_definers(ix: IndexFacts) -> frozenset[str]:
    """The files the index defines the new name in at module level that a barrel's
    `export *` may reach: TypeScript and JavaScript modules, and the component files
    whose script one may re-export. Another language's definition is no module's export."""
    return frozenset(
        d.path
        for d in ix.new_name_defs
        if "::" not in d.parent
        and (grammar_for(d.path) in SCRIPT_GRAMMARS or d.path.endswith(COMPONENT_SUFFIXES))
    )


def reads_census(
    place: Placement, facts: Mapping[str, FileFacts], modules: ModuleSet, edited: Iterable[str]
) -> bool:
    """Whether `shadowing` reads the index's definitions of the new name, so a census cut
    short leaves it unsure: a member target's (`_members`), a fixture target's
    (`_fixtures`), and a module target's with a JavaScript file whose `export *` it
    walks (`_star_walks`, `_other_stars`). `edited` holds the files that keep edits."""
    if place.scope == "member" or place.fixture:
        return True
    return place.scope == "module" and bool(_star_walks(facts, modules, edited))


def _star_walks(
    facts: Mapping[str, FileFacts], modules: ModuleSet, edited: Iterable[str]
) -> list[str]:
    """The parsed JavaScript modules whose `export *` lines may hand out the new name
    beside the target (`_other_stars`): a barrel of the set with more than one, since
    one of a file of the set and another of a module exporting the new name export it
    ambiguously; and a file of the set among `edited` with any, whose explicit export of
    the new name will beat what its `export *` hands out under it."""

    def stars(path: str) -> int:
        ff = facts[path]
        return len(ff.star_specs) if ff.status == "ok" and exports_by_name(ff) else 0

    barrels = {p for p in modules.star_paths if stars(p) > 1}
    return sorted(barrels | {p for p in edited if p in modules.paths and stars(p) > 0})


def _exports(o: Occ, new: str) -> bool:
    """Whether `o` exports a binding under the new name: `export { Bar }`,
    `export { Bar } from`, or an alias that names it (`export { X as Bar }`,
    `export * as Bar from`)."""
    if o.name != new:
        return False
    if o.role == "export_spec":
        return not o.spec
    return o.role == "reexport_spec" or (o.role == "key" and o.spec == "export")


def _other_stars(
    path: str,
    facts: Mapping[str, FileFacts],
    ix: IndexFacts,
    modules: ModuleSet,
    resolve: Resolver,
    new: str,
) -> list[tuple[str, int]]:
    """A JavaScript module of `_star_walks` whose `export *` lines outside the set reach,
    through the barrels the facts read, a module outside the set that exports the new
    name. In a barrel, two `export *` of one name export it ambiguously, and the barrel
    then exports neither; in a file of the set, the renamed target's explicit export
    takes over every import of the name through the file. A module exports it when the
    index defines it there at module level, or its facts bind or export it
    (`_exported_as`); a package may, whatever the index holds; and while the index
    defines it at module level outside the set, so may a module the facts did not read
    (the module set asks for each, `module_set(barrels=True)`, up to MAX_FOLLOW), or one
    an `export *` may name that no include is sure to be (`Resolved` unbound). The
    statement's line is not read, so the file is the site."""
    defines = _module_definers(ix) - modules.paths
    seen = {path, *modules.paths}
    todo = [path]
    while todo:
        holder = facts[todo.pop()]
        for r in (resolve(holder.path, s, holder.grammar) for s in holder.star_specs):
            if r.kind == "external" or (r.kind == "unbound" and defines):
                return [(path, 0)]
            if r.kind != "path" or r.path in seen:
                continue
            seen.add(r.path)
            ff = facts.get(r.path)
            if ff is None or ff.status != "ok":
                if defines:
                    return [(path, 0)]
            elif r.path in defines or _exported_as(ff, new):
                return [(path, 0)]
            else:
                todo.append(r.path)
    return []


def _members(
    facts: Mapping[str, FileFacts],
    ix: IndexFacts,
    place: Placement,
    new: str,
    mixins: frozenset[str],
) -> set[tuple[str, int]]:
    """The index's definitions of the new name in the owner's class family; in the files
    the facts hold, a binding of the new name in the body of one of its classes, which the
    index may record no definition for (`if X: store = None`, a class-body import), and
    `self.new` in one of its methods; and each of those in a class named like another
    base of a subclass (a mixin, `Sites.mixins`), which may come before the owner in the
    subclass's method order. A base the parse cannot name, of a subclass whose class the
    facts do not read, or of a subclass the family read did not reach ('') may be any
    class."""
    family = () if ix.family is None else (ix.family.owner, *ix.family.subclasses, *ix.family.bases)
    classes = {d.qualified_name for d in family}

    def mixin(cls: str) -> bool:
        return "" in mixins or cls in mixins

    out = {
        (d.path, d.start_line)
        for d in ix.new_name_defs
        if d.parent in classes or ("::" in d.parent and mixin(d.parent.rpartition("::")[2]))
    }
    lines = {(d.path, d.start_line, d.name) for d in family}

    def in_family(path: str, cls: Scope) -> bool:
        """`cls` is the owner's body, a family class or a class named like a mixin."""
        return (path, cls.id) in place.owner_scopes or (
            cls.kind == "class" and ((path, cls.line, cls.owner) in lines or mixin(cls.owner))
        )

    for path, ff in facts.items():
        out.update(
            (path, ff.occs[w.decls[0]].line)
            for w in ff.variables
            if w.name == new and in_family(path, ff.scopes[w.scope])
        )
        for o in ff.occs:
            # `self.new` in a method, or in a def or lambda nested in it, whose receiver
            # may be the method's
            method = (
                next((s for s in chain(ff.scopes, o.scope) if s.receiver), None)
                if o.name == new and o.role == "member"
                else None
            )
            cls = class_of(ff, method) if method and method.receiver == o.receiver else None
            if cls is not None and in_family(path, cls):
                out.add((path, o.line))
    return out


def _fixtures(ix: IndexFacts, facts: Mapping[str, FileFacts], new: str) -> set[tuple[str, int]]:
    """Each fixture of the new name in the repository: once the target takes the name, a
    request of either may get the other. The index's fixtures; its functions of the name
    in a test module or a `conftest.py` the facts do not read, since it reads
    `pytest.fixture` alone and records one under another decorator
    (`pytest_asyncio.fixture`) as a function; and in the files the facts hold, a def of
    the name any fixture decorator marks and a string that is the name in a fixture
    decorator's call (`fixture(name="db")`). A `name=` fixture of the new name in a file
    without the old name, and a fixture under another decorator outside the test modules
    (a plugin), stay unseen until the plan reads the files of the new name too. pytest's
    conftest and class visibility is not modelled, so any of them is a conflict."""
    out = {
        (d.path, d.start_line)
        for d in ix.new_name_defs
        if d.kind == "fixture" or (d.kind == "function" and _unread_test_module(d.path, facts))
    }
    for path, ff in facts.items():
        out.update((path, s.line) for s in ff.scopes if s.fixture and s.owner == new)
        out.update(
            (path, o.line)
            for o in ff.occs
            if o.name == new and o.role == "string_exact" and o.call_name.endswith("fixture")
        )
    return out


def _unread_test_module(path: str, facts: Mapping[str, FileFacts]) -> bool:
    """Whether `path` is a Python test module or `conftest.py` the facts do not read."""
    ff = facts.get(path)
    return path.endswith(".py") and is_test_unit_path(path) and (ff is None or ff.status != "ok")
