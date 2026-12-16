"""Pass B of a rename plan: each occurrence of the old name in the parsed files becomes
an edit, an unresolved site with its cause, a mention, or nothing (a use of another
definition of the name). Placement finds the target's declaration tokens first. The
parse decides; the index's edges cross-check a module target's bindings and decide a
member's only where the parse cannot type its receiver. A classifier finds the binding
an occurrence reads; every edit then passes `certain`, which proves that binding is the
target's or leaves the occurrence to the agent, and an occurrence that may read another
binding too is the agent's when that one gives another verdict (`_verdict`). Pure.

A member target's facts must hold its owner's name among their names, so `Owner.old`
and `x = Owner()` resolve to the owner's class, and the file of each subclass in its
family, searched for the names of the family's classes, so the subclass's bases are
read and resolved; a base they do not resolve to a family class counts as another base,
and so do the bases of a subclass whose class they do not read (`foreign_bases`).
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass, field, replace
from operator import attrgetter
from typing import Literal, NamedTuple

from server.code.domain.rename.causes import ATOMIC_CAUSES
from server.code.domain.rename.facts import (
    ATTRIBUTE_LISTS,
    BUILTIN_TYPES,
    DOTTED_NAME,
    DYNAMIC_IMPORTS,
    RECEIVER_WORDS,
    RESOLVED,
    ROOT_FREE,
    ROOT_UNREAD,
    Bindings,
    FileFacts,
    Occ,
    Scope,
    Variable,
    VarKind,
    chain,
    class_of,
    function_of,
    is_script,
    lexical,
    lookup_chain,
    method_of,
    star_binds,
    variables_by_scope,
)
from server.code.domain.rename.index_facts import CALL_EDGE_KINDS, Def, IndexFacts, strong
from server.code.domain.rename.modules import (
    ModuleSet,
    Resolver,
    binds_unseen,
    imported_only,
    indexed_modules,
    may_hold,
    module_attrs,
    names_module,
    names_rooted_module,
    receiver_specs,
)
from server.code.domain.rename.plan import Edit

TargetScope = Literal["module", "member", "nested"]

# The variable kinds that can declare a target of each index kind: a JavaScript variable
# declares the function or class expression it is bound to (`const f = () => {}`).
_VARIABLES: frozenset[VarKind] = frozenset({"const", "let", "var"})
_FUNCTION: frozenset[VarKind] = frozenset({"def", "member"})
_VALUE: frozenset[VarKind] = _VARIABLES | {"assign"}
_CLASS: frozenset[VarKind] = _VARIABLES | {"class"}
DECL_KINDS: dict[str, frozenset[VarKind]] = {
    **dict.fromkeys(("function", "method", "fixture", "test"), _FUNCTION | _VARIABLES),
    "class": _CLASS,
    "interface": frozenset({"interface"}),
    "enum": frozenset({"enum", "class"}),
    "type": frozenset({"type", "interface", "assign"}),
    **dict.fromkeys(("const", "variable", "constant"), _VALUE),
    **dict.fromkeys(("field", "property"), _VALUE | _FUNCTION | {"enum_member"}),
}
_FIELD_KINDS = frozenset({"field", "variable", "property", "constant"})
# What reads an attribute named by a string, by its callee's last segment or two, the
# dunder methods those builtins call (`object.__setattr__(self, "a", v)`), or the namespace
# a subscript reads (`vars(x)["a"]`): the string is the name, not a mention.
_ATTR_LOOKUPS = frozenset(
    {
        "getattr",
        "hasattr",
        "setattr",
        "delattr",
        "attrgetter",
        "methodcaller",
        "patch.object",
        "vars",
        "__getattr__",
        "__getattribute__",
        "__setattr__",
        "__delattr__",
        # JavaScript: a computed member, an `in` test, a spy, reflection
        "[]",
        "in",
        "spyOn",
        "Reflect.get",
        "Reflect.has",
        "Reflect.set",
        "Reflect.deleteProperty",
        "Reflect.defineProperty",
        "Object.defineProperty",
        "hasOwnProperty",
        "hasOwnProperty.call",
        "hasOwn",
    }
)
# ... and what reads a module or a global by name.
_NAME_LOOKUPS = _ATTR_LOOKUPS | {"import_module", "__import__", "globals", "locals"}
# The callee, by its last segment, whose string argument requests a fixture by name
# (`request.getfixturevalue("db")`).
_FIXTURE_LOOKUP = "getfixturevalue"
# Bases every class may have that define no member a rename could collide with.
BASE_ALLOWLIST = frozenset(
    {"object", "ABC", "abc.ABC", "Generic", "typing.Generic", "Protocol", "typing.Protocol"}
)
_MENTION_ROLES = frozenset({"string", "comment", "jsx_text", "text"})
# Roles of a token the parse reads as code: in a stale file, one it finds no use of the
# target may still be one.
_CODE_ROLES = RESOLVED | {"decl", "import_spec", "reexport_spec", "member"}
# The strings and comments _MEMBER_ROLES leaves: a mention for a member or nested target.
_TEXT_ROLES = _MENTION_ROLES | {
    "string_exact",
    "string_dotted",
    "string_annotation",
    "type_name",
    "all_entry",
    "fixture_mark",
}
_SUPER_ARGS = re.compile(r"super\(\s*(\w+)\s*,\s*(\w+)\s*\)")  # super(C, self)
# Tokens that key a property by the variable's name (`{ Foo }`): an edit keeps the key.
_KEYED = frozenset({"shorthand", "pattern"})
# TypeScript and JavaScript tokens that name a property, which only a proven receiver
# ties to a member target (`_proven_other`).
_PROPERTY_ROLES = frozenset({"key", "shorthand", "pattern", "commonjs"})
# The site of a TypeScript or JavaScript occurrence `_proven_other` leaves unproven.
_UNPROVEN: dict[TargetScope, str] = {"module": "unbound_import", "member": "dynamic_dispatch"}
_TARGET_SCOPE: dict[str, TargetScope] = {"module": "module", "class": "member", "object": "member"}
_ANY_NAMESPACE = ""  # every named namespace body merges with every other (`_merged_body`)
_LINE = attrgetter("line")

EDIT, SITE, MENTION, OTHER = "edit", "site", "mention", "other"
# What one occurrence becomes: (EDIT, replacement), (SITE, cause), (MENTION, ""), (OTHER, "").
Verdict = tuple[str, str]
_OTHER: Verdict = (OTHER, "")
_MENTION: Verdict = (MENTION, "")
_REQUEST: Verdict = (SITE, "fixture_request")
_FIRST = (EDIT, SITE, OTHER)  # of two readings of one occurrence, the one that counts


@dataclass(frozen=True, slots=True)
class Placement:
    """Where the target is declared, as its definition files' facts read."""

    scope: TargetScope
    old: str
    kind: str  # the index's kind of the target
    owner: str  # a member target's class; '' otherwise
    decls: frozenset[tuple[str, int]]  # (path, occ index) of the declaration tokens
    variables: frozenset[tuple[str, int]]  # (path, variable id) the declarations bind
    owner_scopes: frozenset[tuple[str, int]]  # member: (path, scope id) of the owner's body
    # member: (path, occ index) of the owner's name in its class statements
    owner_decls: frozenset[tuple[str, int]]
    # pytest requests it by its old name: a function a fixture decorator marks, to the
    # index (`pytest.fixture`) or to its facts (`pytest_asyncio.fixture`), without a
    # `name=` of another name
    fixture: bool


class Unresolved(NamedTuple):
    """A site the agent decides, with its cause; line 0 for a whole file."""

    path: str
    line: int
    cause: str


@dataclass(slots=True)
class Sites:
    edits: dict[str, list[Edit]] = field(default_factory=dict)  # path -> edits by position
    unresolved: list[Unresolved] = field(default_factory=list)
    mentions: list[tuple[str, int]] = field(default_factory=list)
    # path -> the variables a file that keeps its edits renames
    targets: dict[str, frozenset[int]] = field(default_factory=dict)
    # a member target: the last names of the bases besides the family's classes that a
    # family subclass may reach the member through, '' for one that may be any class
    # (`foreign_bases`, an incomplete family)
    mixins: frozenset[str] = frozenset()


def _owners(ff: FileFacts, scope: int) -> list[str]:
    """The names of the classes, functions, object literals and namespaces around
    `scope`, outermost first; '' for an unnamed function, class or object literal, which
    no qualified name matches."""
    return [
        s.owner
        for s in reversed(chain(ff.scopes, scope))
        if s.owner or s.kind in ("function", "class", "object")
    ]


def _target_scope(ff: FileFacts, scope: int) -> TargetScope:
    kind = next(s.kind for s in chain(ff.scopes, scope) if s.kind != "block")
    return _TARGET_SCOPE.get(kind, "nested")


def place(ix: IndexFacts, facts: Mapping[str, FileFacts]) -> Placement | None:
    """The target's declaration tokens in its definition files: binding tokens of the
    old name whose enclosing classes and functions are its qualified name's, and whose
    own kind fits the kind of a target row in their file (a stub folded into the target
    may declare a class that its module assigns). A Python instance attribute, a row of a
    field kind, is declared by `self.x = ...` on its row's line; a method by its def
    alone, so a read on the def's line passes `certain`; a fixture by its decorator's
    `name=` string too when that is the old name, since pytest serves it by that name.
    Any other binding of the same variable (`Foo = wrap(Foo)`, a try/except fallback
    import) declares nothing, and `certain` leaves the variable to the agent; nor does a
    type parameter, which the index does not hold. None when no token is found
    (`definition_not_placed`)."""
    head = ix.target[0]
    owners = head.qualified_name.split("::")[1:-1]
    decls, variables, scopes = set(), set(), set()
    for d in ix.target:
        ff = facts.get(d.path)
        if ff is None or ff.status != "ok":
            continue
        fits = DECL_KINDS.get(d.kind, frozenset())
        for v in ff.variables:
            if v.name != head.name or ff.scopes[v.scope].kind == "annotation":
                continue
            # a TypeScript namespace's member is named like a class's and read through the
            # namespace, which no target scope here follows
            around = _owners(ff, v.scope)
            if around != owners or (_target_scope(ff, v.scope) == "module") == bool(owners):
                continue
            for i, kind in zip(v.decls, v.kinds, strict=True):
                if kind in fits:
                    decls.add((d.path, i))
                    variables.add((d.path, v.id))
                    scopes.add((d.path, v.scope))
        if d.kind not in _FIELD_KINDS:
            continue
        for i, o in enumerate(ff.occs):
            if o.role == "member" and o.name == head.name and o.line == d.start_line:
                method = method_of(ff, o)
                cls = class_of(ff, method) if method is not None else None
                if cls is not None and _owners(ff, cls.id) == owners:
                    decls.add((d.path, i))
                    scopes.add((d.path, cls.id))
    if not decls:
        return None
    path, scope = min(scopes)
    target_scope = _target_scope(facts[path], scope)
    member = target_scope == "member"
    defs = [(p, s) for p, i in decls for s in facts[p].scopes if s.owner_decl == i]
    decls |= {(p, s.fixture_decl) for p, s in defs if s.fixture_name == head.name}
    fixture = head.kind == "fixture" or any(s.fixture for _, s in defs)
    owner_decls = {(p, facts[p].scopes[s].owner_decl) for p, s in scopes} if member else set()
    return Placement(
        scope=target_scope,
        old=head.name,
        kind=head.kind,
        owner=owners[-1] if member else "",
        decls=frozenset(decls),
        variables=frozenset(variables),
        owner_scopes=frozenset(scopes) if member else frozenset(),
        owner_decls=frozenset((p, i) for p, i in owner_decls if i >= 0),
        fixture=fixture and all(s.fixture_name in ("", head.name) for _, s in defs),
    )


@dataclass(slots=True)
class _Plan:
    """What every file's classification reads, computed once."""

    place: Placement
    ix: IndexFacts
    facts: Mapping[str, FileFacts]
    modules: ModuleSet
    resolve: Resolver  # the module a specifier names, once per (path, specifier)
    new: str
    target_ids: frozenset[str]
    other_ids: frozenset[str]
    def_paths: frozenset[str]  # the files of the target's declaration tokens
    family: frozenset[tuple[str, int, str]]  # (path, line, name) of the owner and subclasses
    # a family subclass has a base that is no family class, or bases the facts do not
    # read, or the family read is incomplete: another definition of the member may come
    # first in an instance's method order
    mixed: bool
    # the family defines the member elsewhere too: an override or an overridden member the
    # index records, or another binding of the name in a family class's body
    # (`_body_overrides`)
    overridden: bool
    # (path, class) of each class outside the family that defines the old name
    other_owners: frozenset[tuple[str, str]]
    # a member target's variable in the owner's body has another binding (`save = fast`
    # under an `if`): a read through any receiver may find that one
    rebound: bool

    def can_name(self, path: str) -> bool:
        """Whether the file at `path` can name the target: a nested one is named in its
        definition files alone."""
        return self.place.scope != "nested" or path in self.def_paths


@dataclass(slots=True)
class _File:
    plan: _Plan
    path: str
    ff: FileFacts
    decls: frozenset[int]  # the target's declaration tokens here
    targets: frozenset[int]  # target variables here
    # a member target's owner class, bound here by its class statements alone or by
    # imports of it alone
    owner_vars: frozenset[int]
    unbound: frozenset[int]
    by_scope: Bindings
    # a module target: the module-scope variables of the old name a star import that may
    # supply the target competes with (`_rivals`)
    rivals: frozenset[int]
    # a module target: what facts do not read may bind any name here (`binds_unseen`)
    binds_unseen: bool
    # (enum, name) of each searched name an enum's body here binds, and
    # (_ANY_NAMESPACE, name) of each one a named namespace's body binds (`_merged_names`)
    merged: frozenset[tuple[str, str]]

    def module_var(self, name: str) -> Variable | None:
        found = self.by_scope.get((0, name), ())
        return found[0] if found else None


def bind(
    place: Placement,
    ix: IndexFacts,
    facts: Mapping[str, FileFacts],
    candidates: Set[str],
    states: Mapping[str, str],
    modules: ModuleSet,
    resolve: Resolver,
    new: str,
    *,
    unread: Iterable[Unresolved] = (),
) -> Sites:
    """Every occurrence of the old name in the `candidates` of `facts` as an edit, an
    unresolved site or a mention. The rest of `facts` are files the module set followed,
    which hold no occurrence of the name: one that could not be read has nothing to
    rename. `states` names the files that are `changed` locally or `index_stale`; any
    other file is current. `modules` is the module set of the old name for a module
    target and of the owner for a member target, and `resolve` the resolver it was
    built with. `unread` holds a whole-file site of each file the build could not parse;
    like the site of a candidate whose parse failed, it is kept where the file can name
    the target (`_Plan.can_name`)."""
    classes = (ix.family.owner, *ix.family.subclasses) if ix.family is not None else ()
    mixed = foreign_bases(ix, facts, resolve, modules)
    incomplete = ix.family is not None and not ix.family.complete
    family = frozenset((d.path, d.start_line, d.name) for d in classes)
    overrides = _body_overrides(place, facts, family)
    decls = _by_path(place.decls)
    plan = _Plan(
        place=place,
        ix=ix,
        facts=facts,
        modules=modules,
        resolve=resolve,
        new=new,
        target_ids=ix.target_ids(),
        other_ids=ix.other_ids(),
        def_paths=frozenset(p for p, _ in place.decls),
        family=family,
        mixed=bool(mixed) or incomplete,
        overridden=bool(overrides)
        or (ix.family is not None and bool(ix.family.overriders or ix.family.overridden)),
        other_owners=_other_owners(ix, facts, classes),
        rebound=place.scope == "member"
        and any(
            not decls[path].issuperset(facts[path].variables[vid].decls)
            for path, vid in place.variables
        ),
    )
    # Only a module target is imported; a nested one is named in its own file alone.
    module = place.scope == "module"
    targets = _by_path(place.variables | modules.import_vars if module else place.variables)
    owners = _by_path(
        _owner_vars(place, facts, modules) | modules.import_vars | modules.aliases
        if place.scope == "member"
        else ()
    )
    unbound = _by_path(modules.unbound_vars)
    whole = list(unread)  # a site per file whose occurrences are not classified
    sites = Sites()
    for path, ff in sorted(facts.items()):
        if path not in candidates:
            continue
        if ff.status != "ok":
            cause = "file_too_large" if ff.status == "too_large" else ff.status
            whole.append(Unresolved(path, 0, cause))
            continue
        mine, by_scope = targets.get(path, frozenset()), variables_by_scope(ff)
        f = _File(
            plan=plan,
            path=path,
            ff=ff,
            decls=decls.get(path, frozenset()),
            targets=mine,
            owner_vars=owners.get(path, frozenset()),
            unbound=unbound.get(path, frozenset()),
            by_scope=by_scope,
            rivals=_rivals(plan, path, ff, by_scope, mine) if module else frozenset(),
            binds_unseen=module and binds_unseen(path, ff, resolve, modules.paths),
            merged=_merged_names(ff),
        )
        _bind_file(f, states.get(path, ""), sites)
    whole = [u for u in whole if plan.can_name(u.path)]
    sites.unresolved += [*whole, *_family_sites(ix, mixed), *overrides]
    sites.unresolved = sorted(set(sites.unresolved))
    sites.mentions = sorted(set(sites.mentions))
    mixins = {b for bases in mixed.values() for b in bases}
    sites.mixins = frozenset(mixins | {""} if incomplete else mixins)
    return sites


def _other_owners(
    ix: IndexFacts, facts: Mapping[str, FileFacts], family: Iterable[Def]
) -> frozenset[tuple[str, str]]:
    """(path, class) of each class outside the family that defines the old name, where its
    file's parse reads a class of that name: a nested def's enclosing function is none."""
    mine = {(d.path, d.name) for d in family}
    out = set()
    for d in ix.same_name:
        cls = d.parent.rpartition("::")[2] if "::" in d.parent else ""
        ff = facts.get(d.path)
        if not cls or ff is None or (d.path, cls) in mine:
            continue
        if any(s.kind == "class" and s.owner == cls for s in ff.scopes):
            out.add((d.path, cls))
    return frozenset(out)


def _by_path(pairs: Iterable[tuple[str, int]]) -> dict[str, frozenset[int]]:
    """(path, id) pairs grouped by path."""
    out: dict[str, set[int]] = {}
    for path, n in pairs:
        out.setdefault(path, set()).add(n)
    return {path: frozenset(ns) for path, ns in out.items()}


def _owner_vars(
    place: Placement, facts: Mapping[str, FileFacts], modules: ModuleSet
) -> set[tuple[str, int]]:
    """(path, variable id) of a member target's owner class in its definition files, when
    its class statements alone bind it: `Owner = wrap(Owner)` beside them may leave
    another object, and so may what facts do not read, at module scope, where the set
    traces the file only when nothing may (`ModuleSet.defs`). The module set marks an
    import of the owner, or takes one as an alias, on the same terms."""
    out = set()
    for path, mine in _by_path(place.owner_decls).items():
        ff = facts[path]
        for i in mine:
            v = ff.variables[ff.occs[i].var]
            if mine.issuperset(v.decls) and (v.scope != 0 or path in modules.defs):
                out.add((path, v.id))
    return out


def foreign_bases(
    ix: IndexFacts, facts: Mapping[str, FileFacts], resolve: Resolver, modules: ModuleSet
) -> dict[tuple[str, int], tuple[str, ...]]:
    """(path, line) of each subclass in a member target's family with a base that is not
    allowlisted and not proven one of the family's classes (`_family_base`), with the
    last names of those bases (`Mixin` of `pkg.Mixin`). Such a base may come before the
    owner in the method order of the subclass and of its instances, and may define the
    old or the new name. A base the parse cannot name (`*bases`, a call) is '', which may
    be any class; so are the bases of a subclass whose class the facts do not read
    cleanly: its file was not parsed, was not searched for its name, or holds syntax
    errors. `resolve` is the plan's resolver, and `modules` the owner's module set."""
    if ix.family is None:
        return {}
    owners = modules.import_vars | modules.aliases
    family: dict[str, list[Def]] = {}  # the family's classes by name
    for c in (ix.family.owner, *ix.family.subclasses):
        family.setdefault(c.name, []).append(c)
    bound: dict[str, Bindings] = {}
    out: dict[tuple[str, int], tuple[str, ...]] = {}
    for d in ix.family.subclasses:
        ff = facts.get(d.path)
        scopes = ff.scopes if ff is not None and not ff.has_error else ()
        cls = next(
            (s for s in scopes if (s.kind, s.line, s.owner) == ("class", d.start_line, d.name)),
            None,
        )
        if ff is None or cls is None:
            out[d.path, d.start_line] = ("",)
            continue
        if d.path not in bound:
            bound[d.path] = variables_by_scope(ff)
        foreign = tuple(
            n.rpartition(".")[2] if DOTTED_NAME.fullmatch(n) else ""
            for n in map(_base_name, cls.bases)
            if n not in BASE_ALLOWLIST
            and not _family_base(ff, bound[d.path], cls, n, family, facts, resolve, owners)
        )
        if foreign:
            out[d.path, d.start_line] = foreign
    return out


def _family_base(
    ff: FileFacts,
    bound: Bindings,
    cls: Scope,
    written: str,
    family: Mapping[str, list[Def]],
    facts: Mapping[str, FileFacts],
    resolve: Resolver,
    owners: Set[tuple[str, int]],
) -> bool:
    """Whether the base `written` of `cls` in `ff` is one of the family's classes, by
    name in `family`: its root, read from the scope the class statement runs in, has one
    variable there (`_reached`), bound by that class's statement alone, imported alone
    from that class's file (`_imports_class`), or an import of the owner the module set
    proves (`owners`: (path, variable id), through a re-exporting package too). A
    module-scope root proves nothing beside a star import or code that may bind a name by
    a computed one (`Scope.dynamic`), which may bind it after the binding facts read."""
    head, _, last = written.rpartition(".")
    found = _reached(ff, bound, cls.parent, written.partition(".")[0])
    v = found[0] if len(found) == 1 else None
    if v is None or (v.scope == 0 and (star_binds(ff) or ff.scopes[0].dynamic)):
        return False
    if not head and (
        (ff.path, v.id) in owners or any(_declares_class(ff, v, c) for c in family.get(last, ()))
    ):
        return True
    names = {imp.imported for imp in v.imports} if not head else {last}
    return any(
        _imports_class(ff, v, head, c, facts, resolve) for n in names for c in family.get(n, ())
    )


def _imports_class(
    ff: FileFacts, v: Variable, head: str, c: Def, facts: Mapping[str, FileFacts], resolve: Resolver
) -> bool:
    """Whether every binding of `v` in `ff` imports the class `c`, or for a base read
    through `head` (`models` of `models.Owner`), `c`'s module, from `c`'s file, which
    binds `c`'s name by its class statement alone and nothing it does not read may
    rebind; `head` read as no attribute of a module that may hold another object under
    its name (`may_hold`)."""
    specs = (
        receiver_specs(v, head, ff.grammar)
        if head
        else [imp.module_spec for imp in v.imports if imp.imported == c.name]
    )
    if not specs or len(specs) != len(v.decls):
        return False
    if any(may_hold(a, facts) for a in module_attrs(ff.path, ff.grammar, v, head, resolve)):
        return False
    home = facts.get(c.path)
    if home is None or home.status != "ok" or star_binds(home) or home.scopes[0].dynamic:
        return False
    own = [w for w in home.variables if w.scope == 0 and w.name == c.name]
    return (
        len(own) == 1
        and _declares_class(home, own[0], c)
        and all(resolve(ff.path, s, ff.grammar).path == c.path for s in specs)
    )


def _declares_class(ff: FileFacts, v: Variable, c: Def) -> bool:
    """Whether `c`'s class statement alone binds `v`."""
    return ff.path == c.path and all(
        kind == "class" and ff.occs[i].line == c.start_line
        for i, kind in zip(v.decls, v.kinds, strict=True)
    )


def _base_name(written: str) -> str:
    """A base as written, without its type arguments: `Generic` of `Generic[T]`."""
    return written.partition("[")[0].strip()


def _family_sites(
    ix: IndexFacts, mixed: Mapping[tuple[str, int], tuple[str, ...]]
) -> list[Unresolved]:
    """The family's other definitions of the member, and its subclasses with another
    base, which may hold one; the target's definition when the family read stopped short,
    since a subclass past it may override the member, or when a base outside the index
    may define it."""
    if ix.family is None:
        return []
    out = [
        Unresolved(d.path, d.start_line, cause="override_family")
        for d in (*ix.family.overriders, *ix.family.overridden)
    ]
    out += [Unresolved(path, line, cause="override_family") for path, line in mixed]
    head = ix.target[0]
    if not ix.family.complete:
        out.append(Unresolved(head.path, head.start_line, cause="override_family"))
    if set(ix.family.external_bases) - BASE_ALLOWLIST:
        out.append(Unresolved(head.path, head.start_line, cause="external_base"))
    return out


def _body_overrides(
    place: Placement, facts: Mapping[str, FileFacts], family: Set[tuple[str, int, str]]
) -> list[Unresolved]:
    """Each binding of the old name in the body of a family subclass, which the index may
    record no member for (one under an `if` or a `try`, an import, a `for` or `with`
    target): when it runs, an instance of the subclass reads it, not the target, through
    `self`, `cls` or `super()`. The owner's own other bindings are `_Plan.rebound`."""
    out = []
    for path, ff in facts.items():
        for v in ff.variables:
            s = ff.scopes[v.scope]
            if (
                v.name == place.old
                and (path, s.line, s.owner) in family
                and (path, s.id) not in place.owner_scopes
            ):
                out += [Unresolved(path, ff.occs[i].line, "override_family") for i in v.decls]
    return out


def _bind_file(f: _File, state: str, sites: Sites) -> None:
    """One file's occurrences (`_verdict`), then its state and atomicity: a file with an
    atomic site, or with any site on a read that may be of a target variable, keeps none
    of its edits, since a partly renamed file neither parses nor resolves. In a file
    whose names computed ones may bind (`Scope.dynamic`: `exec`, `setattr`, `locals()`,
    a `__dict__`), or whose TypeScript ambient module or augmentation declares into
    bindings outside the file, any binding or read of the name may be the target's or
    another's, and every occurrence but one in a comment is the agent's
    (`dynamic_scope`), a string too, since `exec` and `eval` run one as code; only its
    definition file names a nested target. A twin of a definition file (a stub or a
    declaration file, or the module one describes) without a declaration of the target,
    which the module set loses (`ModuleSet.lost_twins`), keeps what it declares under the
    name, so no code occurrence there is an edit or no use of the target
    (`unbound_import`)."""
    p, ff = f.plan, f.ff
    dynamic = any(s.dynamic for s in ff.scopes) and p.can_name(f.path)
    twin = f.path in p.modules.lost_twins
    edits: list[Edit] = []
    unresolved: list[Unresolved] = []
    renamed: set[int] = set()  # the variables of the edits
    atomic = False
    file_cause = None
    if state == "changed":
        file_cause = "changed_since_index"
    elif state == "index_stale":
        file_cause = "index_stale_file"
    elif ff.has_error:
        file_cause = "parse_failed"
    # A code occurrence classified as no use of the target may still be one: a stale
    # file's imports resolve against its indexed blob's include edges, and a syntax
    # error's recovery may swallow the binding a name reads. Only its definition file
    # names a nested target, and that file resolves without include edges.
    doubt = file_cause if file_cause in ("index_stale_file", "parse_failed") else None
    if not p.can_name(f.path) or (p.place.scope == "nested" and doubt == "index_stale_file"):
        doubt = None
    for i, o in enumerate(ff.occs):
        if o.name != p.place.old:
            continue
        answers = _answers(o)
        if dynamic and o.role != "comment":
            what, text = SITE, "dynamic_scope"
        else:
            what, text = _verdict(f, i, o, answers)
        if what == EDIT and file_cause:
            what, text = SITE, file_cause
        elif twin and what in (EDIT, OTHER):
            what, text = SITE, "unbound_import"
        elif what == OTHER and doubt and o.role in _CODE_ROLES:
            what, text = SITE, doubt
        if what == EDIT:
            edits.append((o.line, o.col, o.end_col, text))
            if o.var >= 0 and o.role != "member":  # a member keeps its pattern's variable
                renamed.add(o.var)
        elif what == SITE:
            unresolved.append(Unresolved(f.path, o.line, text))
            on_target = any(a.var in f.targets for a in (o, *answers))
            atomic |= on_target or (text in ATOMIC_CAUSES and text != "ambiguous_binding")
        elif what == MENTION:
            sites.mentions.append((f.path, o.line))
    if atomic:
        unresolved += [Unresolved(f.path, n, cause="file_not_edited") for n, *_ in edits]
        edits = []
    sites.unresolved.extend(unresolved)
    if edits:
        sites.edits[f.path] = sorted(edits)
        sites.targets[f.path] = f.targets | renamed


def _merged_body(s: Scope) -> str | None:
    """Which merged bodies `s` is one of: a TypeScript enum's body (a named class scope)
    by the enum's name, and every named namespace's body (`namespace N {}`) as one
    (`_ANY_NAMESPACE`); None for any other scope. TypeScript merges the bodies of one
    namespace however its path is spelled (`namespace A.B`, `namespace A { namespace B }`)
    and reads an outer namespace's members inside an inner one, which no owner matches; an
    enum's name has one spelling."""
    if not s.owner:
        return None
    return s.owner if s.kind == "class" else _ANY_NAMESPACE if s.kind == "block" else None


def _merged_names(ff: FileFacts) -> frozenset[tuple[str, str]]:
    """(`_merged_body`, name) of each searched name bound directly in a TypeScript
    enum's body (its members) or a named namespace's body. TypeScript merges the bodies
    of the declarations of one enum or namespace, so a read in one body may find what
    another binds."""
    return frozenset(
        (body, v.name)
        for v in ff.variables
        if (body := _merged_body(ff.scopes[v.scope])) is not None
        and (body == _ANY_NAMESPACE or "enum_member" in v.kinds)
    )


def _merged_read(f: _File, o: Occ) -> bool:
    """Whether `o` is a read inside an enum's body of a name that a body of that enum in
    the file binds, or inside any named namespace's body of a name that any named
    namespace's body in the file binds (`_merged_names`). TypeScript reads the merged
    declaration's member there, which facts bind only in the body that declares it
    (`enum E { A = 1 }`, then `enum E { B = A }`; `namespace A { export const B = 1 }`,
    then `namespace A.C { [B] }`)."""
    merged = f.merged
    if not merged or o.role not in RESOLVED:
        return False
    return any((_merged_body(s), o.name) in merged for s in chain(f.ff.scopes, o.scope))


def _answers(o: Occ) -> list[Occ]:
    """`o` read through each other binding it may find (`Occ.also`)."""
    if o.role == "member":
        return [replace(o, receiver_var=v, also=()) for v in o.also]
    return [replace(o, var=v, also=()) for v in o.also]


def _verdict(f: _File, i: int, o: Occ, answers: Iterable[Occ]) -> Verdict:
    """What `o` becomes (`_classified`), unless one of the other bindings it may find,
    read as `answers`, makes it something else: past a class or module binding that may
    not run, or by position in an annotation an eager evaluation reads. Then which
    binding it reads is the agent's (`rebound_name`), as it is for a read in an enum's
    or a namespace's body of a name another body may merge into it (`_merged_read`) in a
    file that can name the target."""
    if f.plan.can_name(f.path) and _merged_read(f, o):
        return SITE, "rebound_name"
    got = _classified(f, i, o)
    if any(_classified(f, i, a)[0] != got[0] for a in answers):
        return SITE, "rebound_name"
    return got


def _classified(f: _File, i: int, o: Occ) -> Verdict:
    """`o` by its classifier, a declaration token of the target as an edit; an edit only
    through `certain`, keeping the key a shorthand gives a property (`{ Foo: Bar }`). In
    a TypeScript or JavaScript file, no use of a module or member target only with proof
    (`_proven_other`)."""
    p = f.plan
    got = (EDIT, p.new) if i in f.decls else _CLASSIFIERS[p.place.scope](f, i, o)
    if got[0] == EDIT:
        return certain(f, i, o) or ((EDIT, f"{o.name}: {p.new}") if o.role in _KEYED else got)
    scope = p.place.scope
    if got == _OTHER and scope in _UNPROVEN and is_script(f.ff.grammar):
        return got if _proven_other(f, o) else (SITE, _UNPROVEN[scope])
    return got


def _proven_other(f: _File, o: Occ) -> bool:
    """Whether an occurrence in a TypeScript or JavaScript file, which its classifier
    found is no use of the target, is proven so: scope resolution binds it to another
    declaration, or the value it reads a member of is proven no module of the set and
    no object of the family. For a member target, the member classifier answers so only
    for a proven receiver; a module target's member read needs a receiver proven no
    module (`_no_module`). The module set proves an import and a re-export, and the
    public name an export gives (`export { X as Foo }`), and a label names a statement.
    An object literal's key, method or accessor, and an object type's member, name a
    property of a value no fact reads, which may stand for the target's module (a mock
    factory's `{ Foo: jest.fn() }`) or, for a member target, an object of the owner's
    type; so do a member target's shorthand and CommonJS export, and an assignment
    pattern's shorthand for any target."""
    member = f.plan.place.scope == "member"
    if o.role == "member":
        return member or _no_module(f, o)
    if o.role == "pattern" or _object_member(f.ff, o) or (member and o.role in _PROPERTY_ROLES):
        return False
    if o.role == "key":
        return o.spec == "export"
    return o.var >= 0 or o.role in ("import_spec", "reexport_spec", "label")


def _no_module(f: _File, o: Occ) -> bool:
    """Whether the receiver of `o`, a member read the module classifier found reads no
    module of the set, is proven no module: `this` in a class's method, its class's
    object; or, read by its own name, a variable typed by its annotation or a `new`, or
    an import whose every module is a package's. Any other receiver may hold a module of
    the set: `this` in an object literal's method (`{ ...models, run() { this.Foo } }`),
    a parameter or an untyped variable (`const api = m`), an object's member
    (`s.m.Foo`), what a call returns (`wrap().Foo`), a package's call too
    (`lib.wrap(m).Foo`), or a namespace import of a repository module, which may hand
    the set's module out in a way the set does not read
    (`module.exports = require("./models")`)."""
    if (method := method_of(f.ff, o)) is not None:
        return class_of(f.ff, method).kind == "class"
    if o.receiver_var < 0:
        return False
    v = f.ff.variables[o.receiver_var]
    if o.receiver != v.name:
        return False
    if v.value_type:
        return True
    resolve = f.plan.resolve
    external = (resolve(f.path, i.module_spec, f.ff.grammar).kind == "external" for i in v.imports)
    return bool(v.imports) and imported_only(v) and all(external)


def _object_member(ff: FileFacts, o: Occ) -> bool:
    """Whether `o` declares a member of an object literal or an object type
    (`{ save() {} }`, `{ get save() {} }`, `{ save(): void }`), which names a property as
    a key does."""
    return o.role == "decl" and o.var >= 0 and ff.scopes[ff.variables[o.var].scope].kind == "object"


# ---------------------------------------------------------------------------- the gate


def certain(f: _File, i: int, o: Occ) -> Verdict | None:
    """None when every binding that can reach `o`, an edit by its classifier, is proven
    the target's; else the site the agent decides. Every edit passes here: a binding at
    all, since a free read is what a star import supplies, and facts see neither the
    `__all__` nor the `globals()` of the module it names (`star_import`); a string
    annotation at module scope, where a type checker and `typing.get_type_hints` read one
    binding (`annotation_string`); no binding of its name it may stand for besides the
    target's (`_binding_doubt`), nor for a member target in the owner's body, which any
    read of the member may find (`_Plan.rebound`); no strong edge into another definition
    alone (`_cross_checked`); a proven receiver (`_receiver_doubt`); and a string through
    the definition's own module (`_string_doubt`). The module set proves imports,
    re-exports and module receivers: it holds a file only when what the file exports
    under the name is the target's. A file whose names computed ones may bind never gets
    here, nor does a fixture request: pytest picks the fixture by name when the test
    runs, so its classifier leaves it to the agent (`fixture_request`)."""
    p = f.plan
    if o.role in RESOLVED and o.var < 0 and star_binds(f.ff):
        return SITE, "star_import"
    if o.role == "string_annotation" and o.scope != 0:
        return SITE, "annotation_string"
    v = _renamed(f, o)
    if v is not None and (doubt := _binding_doubt(f, o, v)) is not None:
        return doubt
    if p.rebound:
        return SITE, "rebound_name"
    if i in f.decls:
        return None
    if p.place.scope == "module" and (crossed := _cross_checked(f, o)) is not None:
        return crossed
    if o.role == "member":
        return _receiver_doubt(f, o)
    return _string_doubt(f, o) if o.role == "string_dotted" else None


def _cross_checked(f: _File, o: Occ) -> Verdict | None:
    """An edit on a line the index binds strongly to another definition of the name,
    and not to the target, is ambiguous."""
    p = f.plan
    hits = [
        e for e in p.ix.edges_at.get((f.path, o.line), ()) if strong(e, f.path, p.ix.scip_stale)
    ]
    other = any(e.to_id in p.other_ids for e in hits)
    if other and not any(e.to_id in p.target_ids for e in hits):
        return SITE, "ambiguous_binding"
    return None


def _renamed(f: _File, o: Occ) -> Variable | None:
    """The variable an edit of `o` renames or reads: its own, except a member's, which
    keeps the variable a pattern's shorthand binds (`{ Foo } = m`); the module's binding
    of the name for an `__all__` entry or a string annotation; the binding in its scope
    for a type's own name in the call that makes it."""
    if o.role == "member":
        return None
    if o.var >= 0:
        return f.ff.variables[o.var]
    if o.role in ("all_entry", "string_annotation"):
        return f.module_var(o.name)
    found = f.by_scope.get((o.scope, o.name), ()) if o.role == "type_name" else ()
    return found[0] if found else None


def _binding_doubt(f: _File, o: Occ, v: Variable) -> Verdict | None:
    """`o`, an edit of the variable `v`, may stand for a binding other than the target's
    declaration or an import of it (`_proven`), whatever its position: one of `v`'s own
    (an assignment, another import, a try/except fallback, a `for`, `with` or `except`
    target, `del`, a `global` or `nonlocal` assignment, a parameter, another def or
    class, a walrus, a match capture); of another variable of its name in `v`'s scope (a
    TypeScript type beside a value); or for a read, of a variable of its name in any
    scope it may reach (`_reached`: a later statement of a loop in a class body)
    (`rebound_name`). At module scope, a star import beside it of a module outside the
    set, which may bind the name after it (`star_import`; `binds_unseen`)."""
    seen = (
        _reached(f.ff, f.by_scope, o.scope, o.name)
        if o.role in RESOLVED
        else f.by_scope.get((v.scope, v.name), ())
    )
    if not all(_proven(f, w) for w in (v, *seen)):
        return SITE, "rebound_name"
    if v.scope == 0 and v.id in f.targets and f.binds_unseen:
        return SITE, "star_import"
    return None


def _proven(f: _File, v: Variable) -> bool:
    """Whether every binding of `v` is a declaration token of the target or an import of
    it: the module set marks an import variable only when every binding of it is one."""
    if (f.path, v.id) in f.plan.place.variables:
        return f.decls.issuperset(v.decls)
    return v.id in f.targets


def _reached(ff: FileFacts, bound: Bindings, scope: int, name: str) -> list[Variable]:
    """The variables a read of `name` from `scope` may find, whatever the positions of
    their bindings: those of each scope its lookup chain holds, innermost first, up to the
    first function, comprehension or annotation scope that binds the name, where the name
    is local. A class or module body's binding may not have run when the read does (a
    later statement of a loop, a branch, a `del`), and the read then passes it."""
    out: list[Variable] = []
    for s in lookup_chain(ff.scopes, scope, ff.grammar):
        found = [v for v in bound.get((s.id, name), ()) if lexical(v)]
        out += found
        if found and s.kind not in ("class", "module"):
            break
    return out


def _receiver_doubt(f: _File, o: Occ) -> Verdict | None:
    """A member edit's receiver, proven: its root's bindings read, and bound in the
    occurrence's own def or lambda, or outside every function, since a closure reads the
    binding of a function around it late (a method's `self` from a nested def or
    lambda), unless no statement can rebind it (a JavaScript `const` or import:
    `_constant`); `super()` in a method's own body (`dynamic_dispatch`); its root, and the
    root of the class a typed root names, bound, since a star import may supply either
    when nothing in the file binds it (`star_import`), and each proven (`_root_doubt`):
    the root read from the occurrence's scope, the class's root from each scope its
    class is read in (`_type_scopes`).
    For a member target, a receiver that may be an instance of a subclass (`self`,
    `cls`, `super()`, a typed variable, an edge) reaches the target only when every
    family subclass's bases are family classes the facts read (`dynamic_dispatch`);
    through `self`, `cls` or `super()`, only when the family defines the member nowhere
    else (`override_family`). A receiver that names the owner class itself reads the
    owner's method order."""
    p, ff = f.plan, f.ff
    fn = function_of(ff, o.scope)
    sup = "super" in (o.call_name, o.receiver)
    root = ff.variables[o.receiver_var] if o.receiver_var >= 0 else None
    if o.receiver_var == ROOT_UNREAD:
        return SITE, "dynamic_dispatch"
    if root is not None and ff.scopes[root.scope].kind == "function" and not _constant(ff, root):
        if fn is None or root.scope != fn.id:
            return SITE, "dynamic_dispatch"
    if sup and (fn is None or not fn.receiver):
        return SITE, "dynamic_dispatch"
    cls, typed = _class_name(o, root), _type_root(f, o, root)
    free_root = o.receiver_var == ROOT_FREE and not sup  # `super` names the method's class
    if star_binds(ff) and (free_root or (cls and typed is None)):
        return SITE, "star_import"
    reads = [(root, o.call_name or o.receiver, o.scope)]
    if root is not None and typed is not None:
        reads += [(typed, cls, s) for s in _type_scopes(f, root)]
    for v, dotted, scope in reads:
        if v is not None and (doubt := _root_doubt(f, v, dotted, scope)) is not None:
            return doubt
    if p.place.scope != "member" or (
        root is not None and _names_owner(f, root, o.call_name or o.receiver)
    ):
        return None
    if p.mixed:
        return SITE, "dynamic_dispatch"
    if p.overridden and (sup or o.receiver in RECEIVER_WORDS):
        return SITE, "override_family"
    return None


# JavaScript bindings no later statement can change: what a closure reads late is what
# its function bound.
_CONSTANT_KINDS = frozenset(
    {"const", "import", "import_alias", "default_import", "namespace_import"}
)


def _constant(ff: FileFacts, v: Variable) -> bool:
    return is_script(ff.grammar) and _CONSTANT_KINDS.issuperset(v.kinds)


def _root_doubt(f: _File, v: Variable, dotted: str, scope: int) -> Verdict | None:
    """A variable a member edit's receiver class is read through, as `dotted`, from
    `scope`, with a binding that may not be what the classifier read: another variable
    of its name the read may find (`_reached`: one bound later in a loop of a class body)
    (`rebound_name`); an import and another binding (`models = load()` beside
    `from pkg import models`) (`dynamic_dispatch`); at module scope, a star import,
    which may bind it after its own bindings, unless the module set proves every binding
    of it: a target variable, or the owner class under its own name. Any star import
    counts, since facts read what a module binds only under the searched names
    (`star_import`). A module the receiver reads as an attribute of a repository module
    that may hold another object under its name (`from pkg import models` beside
    `pkg/__init__.py`'s `from .db import models`) (`unbound_import`; `may_hold`). For a
    member target, the owner named by a binding the module set did not prove
    (`_owner_doubt`)."""
    p = f.plan
    if any(w.id != v.id for w in _reached(f.ff, f.by_scope, scope, v.name)):
        return SITE, "rebound_name"
    if v.imports and not imported_only(v):
        return SITE, "dynamic_dispatch"
    proven = v.id in f.targets or (v.id in f.owner_vars and v.name == p.place.owner)
    if v.scope == 0 and star_binds(f.ff) and not proven:
        return SITE, "star_import"
    module = dotted if p.place.scope == "module" else dotted.rpartition(".")[0]
    attrs = module_attrs(f.path, f.ff.grammar, v, module, p.resolve)
    if any(may_hold(a, p.facts) for a in attrs):
        return SITE, "unbound_import"
    return _owner_doubt(f, v, dotted) if p.place.scope == "member" else None


def _owner_doubt(f: _File, v: Variable, dotted: str) -> Verdict | None:
    """For a member target: `dotted`, read through `v`, names the owner class by a
    binding the module set did not prove, which the index's edges do not overrule. An
    import of the owner's name the set left unbound (`unbound_import`); the owner's
    class statement or an import of its name, under any local name, that is not
    `_File.owner_vars` (`Owner = wrap(Owner)`, an import beside a star import), or
    `mod.Owner` through an import of a module outside the set (`dynamic_dispatch`)."""
    p = f.plan
    if v.id in f.unbound:
        return SITE, "unbound_import"
    if dotted == v.name:
        names = any((f.path, d) in p.place.owner_decls for d in v.decls) or any(
            imp.imported == p.place.owner for imp in v.imports
        )
    else:
        head, _, last = dotted.rpartition(".")
        names = last == p.place.owner and bool(receiver_specs(v, head, f.ff.grammar))
    return (SITE, "dynamic_dispatch") if names and not _names_owner(f, v, dotted) else None


def _string_doubt(f: _File, o: Occ) -> Verdict | None:
    """A dotted string names the target only through the module of one of its
    definition files the set traces (`ModuleSet.defs`) other than a stub, which nothing
    imports at run time, under a root the importer's ladder never skips, and when no
    indexed module is the path through the name: an import, and so
    `pkgutil.resolve_name` and `mock.patch`, finds a submodule before an attribute of its
    name (`"myproj.app"` beside `myproj/__init__.py`'s `from .app import app`). A barrel
    or an importer of the set names it as a lookup by name."""
    p = f.plan
    module, segment = o.spec, o.name
    if p.place.scope == "member":  # `pkg.models.Owner.old` names the owner's module
        module, _, segment = o.spec.rpartition(".")
    roots = p.ix.roots.get(f.path, ())
    exact = any(
        names_rooted_module(f.path, m, module, roots)
        for m in p.modules.defs
        if not m.endswith(".pyi")
    )
    if exact and not indexed_modules(f.path, f"{module}.{segment}", roots, p.ix.indexed):
        return None
    return SITE, "name_in_string"


# ---------------------------------------------------------------------------- module targets


def _module(f: _File, i: int, o: Occ) -> Verdict:
    """An occurrence by its role; a call the parse binds to no target that a compiler
    edge binds to it is ambiguous."""
    got = _MODULE_ROLES.get(o.role, _by_mention)(f, i, o)
    if got == _OTHER and o.call and _compiler_edge_into_target(f, o):
        return SITE, "ambiguous_binding"
    return got


def _by_mention(f: _File, i: int, o: Occ) -> Verdict:
    return _MENTION if o.role in _MENTION_ROLES else _OTHER


def _bound(f: _File, i: int, o: Occ) -> Verdict:
    """A declaration or a read of a variable, or a free read, which only a star import
    may supply: under one it may be the target, which `certain` leaves to the agent."""
    p = f.plan
    if o.var < 0:
        return (EDIT, p.new) if star_binds(f.ff) else _OTHER
    v = f.ff.variables[o.var]
    return _fixture_request(f, v) if _requests(f, v) else _read(f, v)


def _read(f: _File, v: Variable) -> Verdict:
    """What a binding or read of `v` is: the target's, an unbound import's, a CommonJS
    module's export's, one a star import that may supply the target competes with, or
    another variable's."""
    if v.id in f.targets:
        return EDIT, f.plan.new
    if v.id in f.unbound:
        return SITE, "unbound_import"
    if _loaded(f.ff, v):
        return SITE, "commonjs_module"
    return (SITE, "star_import") if v.id in f.rivals else _OTHER


def _loaded(ff: FileFacts, v: Variable) -> bool:
    """Whether a CommonJS `require` or a dynamic `import()` binds `v`, whose module the
    set does not follow."""
    return any(ff.occs[d].role == "commonjs" for d in v.decls)


def _rivals(
    p: _Plan,
    path: str,
    ff: FileFacts,
    by_scope: Bindings,
    targets: frozenset[int],
) -> frozenset[int]:
    """The module-scope variables of the old name, other than the target's, that a star
    import which may supply the target competes with, one of a file of the set or of a
    file the set lost: which binding a read finds depends on the statements' order, or
    on whether the star import ran (a try/except fallback)."""
    supply = p.modules.paths | p.modules.lost
    if not any(p.resolve(path, s, ff.grammar).path in supply for s in star_binds(ff)):
        return frozenset()
    return frozenset(v.id for v in by_scope.get((0, p.place.old), ()) if v.id not in targets)


def _into(f: _File, specs: Iterable[str]) -> list[bool]:
    """For each module specifier written in `f`, whether it names a file of the set."""
    p = f.plan
    return [p.resolve(f.path, s, f.ff.grammar).path in p.modules.paths for s in specs]


def _import_spec(f: _File, i: int, o: Occ) -> Verdict:
    """`X` of `from m import X as Y`: the alias stays, and `X` is renamed when `m` is in
    the set."""
    if (f.path, i) in f.plan.modules.unbound_sites:
        return SITE, "unbound_import"
    return (EDIT, f.plan.new) if o.spec and _into(f, [o.spec])[0] else _OTHER


def _reexport(f: _File, i: int, o: Occ) -> Verdict:
    """`export { Foo } from "./m"`: renamed when it re-exports the target; left to the
    agent when the set cannot tell what `./m` exports."""
    if (f.path, i) in f.plan.modules.unbound_sites:
        return SITE, "unbound_import"
    return (EDIT, f.plan.new) if (f.path, i) in f.plan.modules.reexports else _OTHER


def _module_member(f: _File, i: int, o: Occ) -> Verdict:
    """`pm.Foo`: the target's when every import of the receiver names a module in the
    set; left to the agent when only some do, when it starts with a module imported by
    a computed name (`importlib.import_module(x).Foo`), when its root's bindings were
    not read, or when its root is free and a star import may supply it (`certain`); a
    module `require` or `import()` loads is CommonJS's, or a dynamic import's
    (`commonjs_module`). `{ Foo } = m` reads `m.Foo` and keeps its variable
    (`Bar: Foo`). A JavaScript receiver no import into the set names is no use of the
    target only when `_no_module` proves it: through a repository module's export, it
    may be a module (`export * as ns from`) or an object holding the target."""
    dynamic = o.receiver.partition("(")[0].strip() in DYNAMIC_IMPORTS
    if dynamic or o.receiver_var == ROOT_UNREAD:
        return SITE, "dynamic_dispatch"
    if o.receiver_var == ROOT_FREE and star_binds(f.ff):
        return EDIT, f.plan.new
    if o.receiver_var < 0:
        return _OTHER
    v = f.ff.variables[o.receiver_var]
    if _loaded(f.ff, v):
        return SITE, "commonjs_module"
    if v.dynamic_module:
        return SITE, "dynamic_dispatch"
    if (f.path, i) in f.plan.modules.unbound_sites:
        return SITE, "unbound_import"
    into = _into(f, receiver_specs(v, o.receiver, f.ff.grammar))
    if not any(into):
        return _OTHER
    if not all(into):
        return SITE, "unbound_import"
    return EDIT, (f"{f.plan.new}: {o.name}" if o.var >= 0 else f.plan.new)


def _all_entry(f: _File, i: int, o: Occ) -> Verdict:
    """An `__all__` entry exports the module's binding of the name; with none, what a
    star import of the set supplies in a file of the set, or what another star import
    may supply; with no star import, what the module's `__getattr__` returns (PEP 562),
    which may be the target."""
    v = f.module_var(o.name)
    if v is not None:
        return _read(f, v)
    if f.path in f.plan.modules.paths:
        return EDIT, f.plan.new
    return SITE, "star_import" if f.ff.star_specs else "name_in_string"


def _dotted(f: _File, i: int, o: Occ) -> Verdict:
    """`"pkg.models.Foo"` (a `mock.patch` target) names the module it is defined in, and
    `"pkg.models.Foo.save"` a method of it."""
    return _string_module(f, o.spec)


def _string_module(f: _File, dotted: str) -> Verdict:
    """A module named in a string: a file of the set when that file's module is or ends
    with it, which `certain` checks is the definition's own module; left to the agent
    when the set cannot tell what the module exports (a file the set lost, or an indexed
    module that was not read or did not parse, which may re-export the target through a
    star import); else a mention."""
    p = f.plan
    if any(names_module(m, dotted) for m in p.modules.paths):
        return EDIT, p.new
    lost = any(names_module(m, dotted) for m in p.modules.lost)
    unread = any(
        m not in p.facts or p.facts[m].status != "ok"
        for m in indexed_modules(f.path, dotted, p.ix.roots.get(f.path, ()), p.ix.indexed)
    )
    return (SITE, "name_in_string") if lost or unread else _MENTION


def _annotation(f: _File, i: int, o: Occ) -> Verdict:
    """A string annotation is read late, by a type checker from its own scope and by
    `typing.get_type_hints` from the module's: the exact name of the target, bound by
    either, is renamed inside its quotes, which `certain` allows only at module scope,
    where the two read one binding. Within a larger annotation, or bound by neither, it
    is left to the agent."""
    seen = [v for v in (_visible(f, o.scope, o.name), f.module_var(o.name)) if v is not None]
    if not seen:
        return SITE, "annotation_string"
    got = min((_read(f, v) for v in seen), key=lambda verdict: _FIRST.index(verdict[0]))
    return (SITE, "annotation_string") if got[0] == EDIT and o.spec != o.name else got


def _lookup(lookups: frozenset[str]) -> Callable[[_File, int, Occ], Verdict]:
    """A string that reads a name: one of `lookups` by its callee's last segment
    (`getattr`) or last two (`mock.patch.object`); for a fixture target, a request of it
    by name (`_FIXTURE_LOOKUP`). A parametrize string is a mention: its argvalues and ids
    name no fixture, and its argnames an argument the test requests by a parameter or a
    `usefixtures` mark, which is the site."""

    def rule(f: _File, i: int, o: Occ) -> Verdict:
        parts = o.call_name.rsplit(".", 2)
        if f.plan.place.fixture and parts[-1] == _FIXTURE_LOOKUP:
            return _REQUEST
        hit = parts[-1] in lookups or ".".join(parts[-2:]) in lookups
        return (SITE, "name_in_string") if hit else _MENTION

    return rule


def _type_name(f: _File, i: int, o: Occ) -> Verdict:
    """The first argument of a call that makes a type, `Foo = namedtuple("Foo", ...)`:
    the type's own name, renamed with the variable the assignment binds. Any other first
    argument of such a call names a type by a string, for the agent."""
    bound = f.by_scope.get((o.scope, o.name), ()) if o.spec == o.name else ()
    return _read(f, bound[0]) if bound else (SITE, "name_in_string")


def _keyword(f: _File, i: int, o: Occ) -> Verdict:
    """A keyword argument names an attribute of what `mock.patch.multiple` patches; for
    a Python class's field it may set the field; else it is another function's."""
    callee = o.receiver.rsplit(".", 2)
    if callee[-2:] == ["patch", "multiple"]:
        return SITE, "name_in_string"
    field_target = f.plan.place.kind in _FIELD_KINDS and not is_script(f.ff.grammar)
    if field_target and f.plan.place.scope == "member":
        return SITE, "keyword_argument"
    return _OTHER


def _fixture_mark(f: _File, i: int, o: Occ) -> Verdict:
    """`usefixtures("old")` requests a fixture target by name (`fixture_request`)."""
    return _REQUEST if f.plan.place.fixture else _MENTION


_MODULE_ROLES: dict[str, Callable[[_File, int, Occ], Verdict]] = {
    **dict.fromkeys(("decl", "ref", "type_ref", "export_spec", "shorthand"), _bound),
    "import_spec": _import_spec,
    "reexport_spec": _reexport,
    "member": _module_member,
    "all_entry": _all_entry,
    "string_dotted": _dotted,
    "string_annotation": _annotation,
    "type_name": _type_name,
    "kwarg": _keyword,
    "string_exact": _lookup(_NAME_LOOKUPS),
    "fixture_mark": _fixture_mark,
    "commonjs": lambda f, i, o: (SITE, "commonjs_module"),
}


def _compiler_edge_into_target(f: _File, o: Occ) -> bool:
    p = f.plan
    if f.path in p.ix.scip_stale:
        return False
    hits = p.ix.edges_at.get((f.path, o.line), ())
    return any(e.tier == "scip" and e.to_id in p.target_ids for e in hits)


# ---------------------------------------------------------------------------- fixtures


def _requests(f: _File, v: Variable) -> bool:
    """Whether `v` is a parameter that may request a fixture target."""
    return f.plan.place.fixture and v.id not in f.targets and "param" in v.kinds


def _fixture_request(f: _File, param: Variable) -> Verdict:
    """A parameter of a test (`test*`), of a fixture, or of a function the index's
    `fixture_use` edges leave from requests the fixture of its name, and every read of
    it is the request's value. pytest picks that fixture when the test runs: a conftest
    or class nearer the test, a plugin, a parametrize mark or hook, or the fixture the
    requesting one overrides may answer, which no static rule proves, so each is the
    agent's (`fixture_request`)."""
    fn = f.ff.scopes[param.scope]
    edges = f.plan.ix.edges_at.get((f.path, fn.line), ())
    requests = (
        fn.fixture or fn.owner.startswith("test") or any(e.kind == "fixture_use" for e in edges)
    )
    return _REQUEST if requests else _OTHER


# ---------------------------------------------------------------------------- member targets


def _member_target(f: _File, i: int, o: Occ) -> Verdict:
    p = f.plan
    if o.var in f.targets:
        return EDIT, p.new
    if o.var >= 0 and _requests(f, f.ff.variables[o.var]):
        return _fixture_request(f, f.ff.variables[o.var])
    rule = _structural if _object_member(f.ff, o) else _MEMBER_ROLES.get(o.role)
    if rule is None:
        return _MENTION if o.role in _TEXT_ROLES else _OTHER
    got = rule(f, i, o)
    if got[0] == EDIT and o.role == "member" and o.var >= 0:
        # `{ old } = x` binds a variable of the name too, which keeps it
        return EDIT, f"{p.new}: {o.name}"
    return got


def _in_family(f: _File, cls: Scope) -> bool:
    return (f.path, cls.id) in f.plan.place.owner_scopes or (
        (f.path, cls.line, cls.owner) in f.plan.family
    )


def _member_access(f: _File, i: int, o: Occ) -> Verdict:
    """`self.old`, `super().old`, `Owner.old`, `x.old` with `x = Owner()`; then the
    index's call edges on the line; else the receiver's type is unknown. `self.old` and
    `super().old` in a family class name the target, which `certain` checks no other
    definition of the member may come before in the method order. `self.old` in a class
    outside the family that does not define the name may still reach the target,
    through a mixin or a subclass deeper than the family reads."""
    p = f.plan
    method = method_of(f.ff, o) if o.receiver in RECEIVER_WORDS else None
    if method is not None:
        home = class_of(f.ff, method)
        if _in_family(f, home):
            return EDIT, p.new
        if (home.id, p.place.old) in f.by_scope or (f.path, home.owner) in p.other_owners:
            return _OTHER
    if "super" in (o.call_name, o.receiver):
        cls = _super_class(f, o)
        bases = cls.bases if cls is not None and _in_family(f, cls) else ()
        if any(_base_name(b).rpartition(".")[2] == p.place.owner for b in bases):
            return EDIT, p.new
    typed = _typed(f, o)
    return typed if typed is not None else _by_edges(f, o)


def _super_class(f: _File, o: Occ) -> Scope | None:
    """The class whose bases a `super` receiver reads: `super()` in one of its methods'
    own body, or `super(C, self)` naming the method's class and receiver. In a nested def
    or lambda it reads none the plan can tell."""
    method = function_of(f.ff, o.scope)
    if method is None or not method.receiver:
        return None
    cls = class_of(f.ff, method)
    if o.receiver in ("super()", "super"):
        return cls
    args = _SUPER_ARGS.fullmatch(o.receiver)
    return cls if args is not None and args.groups() == (cls.owner, method.receiver) else None


def _names_owner(f: _File, v: Variable, dotted: str) -> bool:
    """Whether `dotted`, read through the variable `v` of its root, is the owner class:
    the owner's own name (`_File.owner_vars`), or `mod.Owner` with every import of `mod`
    the owner's module, which `certain` checks binds `mod` alone."""
    if dotted == v.name:
        return v.id in f.owner_vars
    head, _, last = dotted.rpartition(".")
    into = _into(f, receiver_specs(v, head, f.ff.grammar)) if last == f.plan.place.owner else []
    return bool(into) and all(into)


def _typed(f: _File, o: Occ) -> Verdict | None:
    """The receiver's class when the parse knows it: the owner (an edit), a builtin or
    another class that defines the name (no use of the target), or None. A receiver
    that calls the owner (`Owner().old`) is an instance of it."""
    if o.receiver_var < 0:
        return None
    v = f.ff.variables[o.receiver_var]
    if _names_owner(f, v, o.call_name or o.receiver):
        return EDIT, f.plan.new
    if o.receiver != v.name or not v.value_type:
        return None
    if v.value_type in BUILTIN_TYPES:
        return _OTHER
    cls = _type_root(f, o, v)
    if cls is not None and _names_owner(f, cls, v.value_type):
        return EDIT, f.plan.new
    return _OTHER if cls is not None and _other_class(f, cls, v.value_type) else None


def _class_name(o: Occ, v: Variable | None) -> str:
    """The class, as written, that `v`, `o`'s receiver itself, is typed by (`Owner` of
    `x = Owner()`, `mod.Owner` of `x: mod.Owner`); '' for none or a builtin."""
    if v is None or o.receiver != v.name or v.value_type in BUILTIN_TYPES:
        return ""
    return v.value_type


def _type_root(f: _File, o: Occ, v: Variable | None) -> Variable | None:
    """The variable the root of a typed receiver's class names (`Owner` of `x = Owner()`,
    `mod` of `x: mod.Owner`): the same one from every scope `_type_scopes` reads the
    class in, else None."""
    cls = _class_name(o, v)
    if not cls or v is None:
        return None
    roots = [_visible(f, s, cls.partition(".")[0]) for s in _type_scopes(f, v)]
    return roots[0] if all(r is roots[0] for r in roots) else None


def _type_scopes(f: _File, v: Variable) -> set[int]:
    """The scopes the class each binding of `v` types it with is read from: where an
    assignment runs (`x = Owner()`, `x: Owner = ...`), and for a parameter the scope
    around its def, where its annotation is evaluated: a method's class body, or the
    def's annotation scope, which sees it (PEP 649, PEP 695)."""
    ff = f.ff
    scopes = (ff.occs[d].scope for d in v.decls)
    return {
        ff.scopes[s].parent if kind == "param" else s
        for s, kind in zip(scopes, v.kinds, strict=True)
    }


def _visible(f: _File, scope: int, name: str) -> Variable | None:
    """The variable `name` read late from `scope` finds: a binding anywhere in a scope
    the read sees counts."""
    found = _reached(f.ff, f.by_scope, scope, name)
    return found[0] if found else None


def _other_class(f: _File, cls: Variable, dotted: str) -> bool:
    """Whether `dotted`, read through `cls`, the variable of its root, is a class outside
    the family that defines the old name (`_Plan.other_owners`). A class this file binds
    other than by an import is matched by its own name in this file; an imported one by
    the file each import of it resolves to and its name there, and is no match when one
    resolves to no file."""
    p = f.plan
    head, _, last = dotted.rpartition(".")
    if head:  # `mod.Other` through `import pkg.mod as mod`
        pairs = [(spec, last) for spec in receiver_specs(cls, head, f.ff.grammar)]
    else:
        pairs = [(imp.module_spec, imp.imported) for imp in cls.imports]
    found = [(p.resolve(f.path, spec, f.ff.grammar), name) for spec, name in pairs]
    imported = all(r.kind == "path" and (r.path, name) in p.other_owners for r, name in found)
    if not imported_only(cls):  # bound here other than by an import
        return not head and (f.path, dotted) in p.other_owners and imported
    return bool(found) and imported


def _by_edges(f: _File, o: Occ) -> Verdict:
    p = f.plan
    hits = [e for e in p.ix.edges_at.get((f.path, o.line), ()) if e.kind in CALL_EDGE_KINDS]
    sure = [e for e in hits if strong(e, f.path, p.ix.scip_stale)]
    into_target = any(e.to_id in p.target_ids for e in sure)
    elsewhere = any(e.to_id in p.other_ids for e in sure)
    if into_target and elsewhere:
        return SITE, "ambiguous_binding"
    if (into_target or elsewhere) and _alone(f.ff, o):
        return (EDIT, p.new) if into_target else _OTHER
    if any(e.to_id in p.target_ids for e in hits) and not into_target:
        return SITE, "weak_binding"
    return SITE, "dynamic_dispatch"


def _alone(ff: FileFacts, o: Occ) -> bool:
    """Whether `o` is the only member occurrence of its name on its line: an edge on the
    line then binds it."""
    lo = bisect.bisect_left(ff.occs, o.line, key=_LINE)
    hi = bisect.bisect_right(ff.occs, o.line, lo=lo, key=_LINE)
    return sum(x.role == "member" and x.name == o.name for x in ff.occs[lo:hi]) == 1


def _structural(f: _File, i: int, o: Occ) -> Verdict:
    """A property an object literal names, by a key, a shorthand, a method or an
    accessor, or an object type declares: a member of an interface or a type the object
    may be (`structural_member`)."""
    owner = f.plan.ix.family.owner.kind if f.plan.ix.family is not None else ""
    return (SITE, "structural_member") if owner in ("interface", "type") else _OTHER


def _member_dotted(f: _File, i: int, o: Occ) -> Verdict:
    """`"pkg.models.Owner.old"` names the member through its class's module, and
    `"pkg.sub.Sub.old"` through a subclass in its family, which inherits it, for the
    agent."""
    module, _, cls = o.spec.rpartition(".")
    if cls == f.plan.place.owner:
        return _string_module(f, module)
    return (SITE, "name_in_string") if any(n == cls for *_, n in f.plan.family) else _MENTION


_MEMBER_ROLES: dict[str, Callable[[_File, int, Occ], Verdict]] = {
    "member": _member_access,
    **dict.fromkeys(("key", "shorthand"), _structural),
    "kwarg": _keyword,
    "type_name": _type_name,
    "string_exact": _lookup(_ATTR_LOOKUPS | ATTRIBUTE_LISTS),
    "string_dotted": _member_dotted,
    "fixture_mark": _fixture_mark,
}


# ---------------------------------------------------------------------------- nested targets


def _nested(f: _File, i: int, o: Occ) -> Verdict:
    """A definition inside a function: only its own file can name it, where a string
    annotation never stands at module scope (`certain`)."""
    if o.var in f.targets:
        return EDIT, f.plan.new
    rule = _NESTED_ROLES.get(o.role) if f.plan.can_name(f.path) else None
    if rule is not None:
        return rule(f, i, o)
    return _MENTION if o.role in _TEXT_ROLES else _OTHER


_NESTED_ROLES: dict[str, Callable[[_File, int, Occ], Verdict]] = {
    "type_name": _type_name,
    "string_annotation": _annotation,
}


_CLASSIFIERS: dict[TargetScope, Callable[[_File, int, Occ], Verdict]] = {
    "module": _module,
    "member": _member_target,
    "nested": _nested,
}
