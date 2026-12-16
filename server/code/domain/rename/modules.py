"""Which import bindings of a name are the rename target. An import's module resolves to
a repository file with the index's own import ladder, the importer's manifest and
conftest roots included, run against the file's include edges and the indexed package
markers of the directories above it, as the ingest ran it; a dotted name read through a
package (`pkg.models` after `import pkg`) is its indexed submodule, but the read takes
what the package's module binds under the name first (`module_attrs`). An include whose
module only ends with an absolute specifier, under no root the ladder knows, leaves it
unbound, since another module of the name may be meant. A binding is the target's when
that file defines or re-exports the name: the module set, grown to a fixpoint through
re-exports and star imports. The set holds a file only when what it exports under the
name is proven: a star import of a module outside the set may bind any name, since facts
see neither its `__all__` nor what it sets through `globals()`, and so may the file's own
`exec` or `setattr` (`binds_unseen`); a binding beside an import or a declaration may
leave another object. `from pkg import Foo` names the target through `pkg` only: when
`pkg/Foo.py` is a submodule, it binds that module. Pure.

A TypeScript or JavaScript specifier resolves with the ingest's candidate ladder against
the importer's include edges (`_typescript`). Only a namespace import (`import * as m`)
binds a module the set follows, so `m.Foo` and `const { Foo } = m` are the receivers
through a module; an import binds the name it imports from the module, and re-exports it
when an `export` names it; a barrel re-exports what `export { Foo } from` and
`export * from` name and binds none of it, and its explicit export of another binding
under the name beats `export *`. A JavaScript file and its declaration file (`x.js`,
`x.d.ts`) are twins (`_traced`).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field
from typing import Literal, NamedTuple

from server.code.domain.extract.lang_python import (
    STUB_SCOPE,
    first_present_candidate,
    join_spec,
    module_files,
    module_scope,
    roots_for,
)
from server.code.domain.extract.lang_typescript import _ROOT_ALIASES, IMPORT_EXTS
from server.code.domain.extract.lang_typescript_imports import import_candidates, package_dirs_for
from server.code.domain.rename.facts import (
    DOTTED_NAME,
    FileFacts,
    Occ,
    Variable,
    exports_by_name,
    is_script,
    star_binds,
)
from server.code.domain.rename.limits import MAX_FOLLOW


@dataclass(frozen=True, slots=True)
class Resolved:
    # unbound: should or may name a repository file, and no include is sure to be it
    kind: Literal["path", "external", "unbound"]
    path: str = ""


EXTERNAL = Resolved("external")  # a package, the standard library
UNBOUND = Resolved("unbound")
# (path, module specifier written there, the file's grammar) -> what it names
Resolver = Callable[[str, str, str], Resolved]
GETATTR = "__getattr__"  # a module's: answers for an attribute it lacks (PEP 562)


@dataclass(frozen=True, slots=True)
class ModuleSet:
    paths: frozenset[str]  # the files that define or re-export the name
    # the definition files whose binding of the name the set traces (`_traced`): a
    # dotted string names the target only through one of them, and a member target's
    # owner is proven in one; one whose TypeScript or JavaScript module does not export
    # it under the name is `lost` too
    defs: frozenset[str]
    # the files with a star import of a file of `paths`; all of them only when `facts`
    # holds every file that star-imports a file of the set, those without the name
    # included: the handler adds them from the index's include edges into the set's files
    star_paths: frozenset[str]
    import_vars: frozenset[tuple[str, int]]  # (path, variable id): imports of the target
    # (path, variable id): `from m import X as Y` of the target, which binds another name
    aliases: frozenset[tuple[str, int]]
    reexports: frozenset[tuple[str, int]]  # (path, occ index): `export {X} from` of the target
    # (path, variable id): imports of the name whose module is unbound (`Resolved`), is
    # not read yet (in `follow`), was not read or parsed, or is lost (it exports the name
    # from what cannot be traced); whose imports disagree (a try/except fallback from
    # another module); or that are bound other than by imports, sit at module scope
    # beside a star import of a module outside the set, or are bound in a class body,
    # whose reads go through `self` or the class
    unbound_vars: frozenset[tuple[str, int]]
    # (path, occ index): an aliased import or a module's member of the name whose module
    # is not read yet, was not read or parsed, or is lost; or a member through a receiver
    # outside the set that a repository module may hold a module of the set under the
    # name of (`may_hold`)
    unbound_sites: frozenset[tuple[str, int]]
    # the files outside `paths` that may export the target under its name in a way the
    # set cannot trace, so a dotted string naming one is left to the agent: a definition
    # file the set cannot trace or whose module does not export the target under the
    # name, or its stub twin with no declaration (`_traced`), and the files `_pending`
    # loses
    lost: frozenset[str]
    # the twins of definition files (`_twins`) without declaration tokens of their own,
    # outside `paths`: each keeps what it declares under the name (`_traced`)
    lost_twins: frozenset[str]
    # Files to read before the next round, each with the names to read it for besides the
    # set's name and the names its facts already hold: a module a receiver reads an
    # attribute of is read for that attribute and `__getattr__` (`module_attrs`). Until a
    # file is read, imports and receivers through it are unbound.
    follow: tuple[tuple[str, tuple[str, ...]], ...]


def module_name(path: str) -> str:
    """The module a Python file is to an import: `pkg/__init__.py` and `pkg.pyi` are `pkg`."""
    return module_scope(path).removesuffix(f".{STUB_SCOPE}").removesuffix(".__init__")


def names_module(path: str, dotted: str) -> bool:
    """Whether `dotted` names the module of `path`, whole or as its trailing part."""
    mod = module_name(path)
    return bool(dotted) and (mod == dotted or mod.endswith(f".{dotted}"))


def names_rooted_module(holder: str, path: str, dotted: str, roots: tuple[str, ...]) -> bool:
    """Whether `dotted`, imported from `holder`, is the module of `path` under a root
    `holder`'s import ladder never skips: the repository root, a `src/` directory, or one
    of `roots`, the roots `holder`'s manifests and conftest files declare. The importer's
    own directory and its ancestors are roots only while they are not packages, which a
    module named in a string cannot tell."""
    mod = module_name(path)
    return any(
        mod == (f"{r.replace('/', '.')}.{dotted}" if r else dotted)
        for r in roots_for(holder, roots)
        if r in roots or r.rpartition("/")[2] in ("", "src")
    )


def indexed_modules(
    holder: str, dotted: str, roots: tuple[str, ...], indexed: Set[str]
) -> list[str]:
    """The indexed files `dotted`, imported from `holder`, may be under any root of
    `holder`'s import ladder, the `roots` its manifests and conftest files declare
    included."""
    rel = dotted.replace(".", "/")
    return [
        c
        for r in roots_for(holder, roots)
        for c in module_files(f"{r}/{rel}" if r else rel)
        if c in indexed
    ]


def _python(
    path: str,
    spec: str,
    includes: frozenset[str],
    roots: tuple[str, ...],
    indexed: Set[str],
    written: Sequence[str],
) -> Resolved:
    # The ingest's ladder saw every live path, so the indexed package markers above the
    # importer join its includes: inside a package, `import json` never names a sibling.
    packages = _packages(path, indexed)
    present = {*includes, *(f"{d}/__init__.py" for d in packages)}
    hit = first_present_candidate(path, spec, present, roots) or _submodule(
        path, spec, present, roots, indexed
    )
    if hit:
        return Resolved("path", hit)
    # An include whose module only ends with the spec, under no root the ladder knows,
    # may be another module of that name (`app/utils/json.py` beside the standard
    # library's `json`), or a root the layout did not declare; one under a package the
    # importer sits in is neither, since the ladder never reads that package as a root.
    inside = {f"{d.replace('/', '.')}.{spec}" for d in packages}
    if spec.startswith(".") or any(
        names_module(p, spec) and module_name(p) not in inside for p in includes
    ):
        return UNBOUND
    return EXTERNAL


def _packages(path: str, indexed: Set[str]) -> list[str]:
    """The directories above `path` whose `__init__.py` is indexed, nearest first."""
    out = []
    d = path.rpartition("/")[0]
    while d:
        if f"{d}/__init__.py" in indexed:
            out.append(d)
        d = d.rpartition("/")[0]
    return out


def _submodule(
    path: str, spec: str, present: set[str], roots: tuple[str, ...], indexed: Set[str]
) -> str:
    """The indexed file of a dotted name that no include is, read through a package
    (`pkg.models` after `import pkg`): the interpreter finds a submodule in the
    directory of its package. The longest prefix the ladder resolves decides: a package
    maps the rest of the name onto its directory, a plain module holds the rest as
    attributes ('')."""
    level = len(spec) - len(spec.lstrip("."))
    parts = spec[level:].split(".")
    for k in range(len(parts) - 1, 0, -1):
        hit = first_present_candidate(path, spec[:level] + ".".join(parts[:k]), present, roots)
        if not hit:
            continue
        stem, _, init = hit.rpartition("/")
        if init not in ("__init__.py", "__init__.pyi"):
            return ""
        files = module_files(f"{stem}/{'/'.join(parts[k:])}")
        return next((c for c in files if c in indexed), "")
    return ""


# TypeScript and JavaScript specifiers that name a repository file whether or not one
# matches: absolute ones, and the root aliases, subpath imports and SvelteKit's `$lib`
# that a bundler or `package.json` maps.
_LOCAL_SPECS = ("/", "#", "$lib", *_ROOT_ALIASES)
# The head of a path alias, which names no directory: `@app/`, `~/`, `#`, `$lib/`.
_ALIAS_HEAD = re.compile(r"@[^/]*/|[~#]/?|\$lib/")


def _typescript(
    path: str,
    spec: str,
    includes: frozenset[str],
    roots: tuple[str, ...],
    indexed: Set[str],
    written: Sequence[str],
) -> Resolved:
    """The first file of the ingest's candidate ladder among the importer's includes; for
    a relative specifier, among the indexed files too, since the ladder reads no other
    input.

    Another specifier may name a file the ingest resolved through a `tsconfig` path
    alias, `baseUrl` or a workspace package's `exports` table, which only the ingest
    reads. It names the one include whose path, without its extension or `/index`, ends
    with the specifier's last one or two segments, after any alias head (`@app/`, `~/`,
    `#`, `$lib/`) and extension are dropped: `@app/models.js` matches `.../models`. An
    npm scope reads as an alias head too (`@tanstack/react-query`), so that include must
    be one no other specifier the file writes may name (`_named`); `includes` holds the
    file's direct edges, not a barrel's forwards.

    Otherwise a relative or local specifier, or one an include may be, is unbound, and
    any other is a package. An include may be it when several match, when the one that
    matches is another specifier's, when one ends with its last segment, when one is
    under a directory of the workspace package it names, or when no specifier the file
    writes may name one (`_named`): that include came through an alias whose name does
    not end like its file (`"@env": ["src/environments/environment.ts"]`)."""
    cands = import_candidates(path, spec)
    hit = next((c for c in cands if c in includes), "")
    if not hit and spec.startswith("."):
        hit = next((c for c in cands if c in indexed), "")
    if hit:
        return Resolved("path", hit)
    if spec.startswith("."):
        return UNBOUND
    tail = _tail(spec)
    stems = [(p, f"/{_stem(p)}") for p in includes]
    found = [p for p, stem in stems if stem.endswith(tail)]
    if len(found) == 1 and not _named(path, found, [s for s in written if s != spec]):
        return Resolved("path", found[0])
    last = "/" + tail.rpartition("/")[2]
    dirs = tuple(f"{d}/" for d in package_dirs_for(spec))
    may = (
        found
        or spec.startswith(_LOCAL_SPECS)
        or any(stem.endswith(last) or p.startswith(dirs) for p, stem in stems)
        or len(_named(path, includes, written)) < len(includes)
    )
    return UNBOUND if may else EXTERNAL


def _tail(spec: str) -> str:
    """The end of a path a non-relative specifier names: its last two segments past an
    alias head, without an extension (`/models/user` of `@app/models/user.js`)."""
    head = _ALIAS_HEAD.match(spec)
    parts = _stem(spec[head.end() if head else 0 :].strip("/")).split("/")
    return "/" + "/".join(parts[-2:])


def _named(path: str, includes: Iterable[str], written: Sequence[str]) -> set[str]:
    """The `includes` a specifier of `written`, written in `path`, may name: a candidate
    of its ladder, or for a non-relative one, an include its end matches (`_tail`)."""
    ladder = {c for s in written for c in import_candidates(path, s)}
    tails = tuple(_tail(s) for s in written if not s.startswith("."))
    return {p for p in includes if p in ladder or f"/{_stem(p)}".endswith(tails)}


_EXTS_LONGEST_FIRST = tuple(sorted(IMPORT_EXTS, key=len, reverse=True))  # `.d.ts` before `.ts`


def _stem(path: str) -> str:
    """A TypeScript or JavaScript file's path without its extension or `/index`."""
    for ext in _EXTS_LONGEST_FIRST:
        if path.endswith(ext):
            path = path[: -len(ext)]
            break
    return path.removesuffix("/index")


_RESOLVERS: dict[
    str, Callable[[str, str, frozenset[str], tuple[str, ...], Set[str], Sequence[str]], Resolved]
] = {
    "python": _python,
    "typescript": _typescript,
    "tsx": _typescript,
    "javascript": _typescript,
}


def resolve_spec(
    path: str,
    spec: str,
    grammar: str,
    includes: Mapping[str, frozenset[str]],
    roots: Mapping[str, tuple[str, ...]],
    indexed: Set[str],
    written: Sequence[str],
) -> Resolved:
    """The file a module specifier written in `path` names, against `path`'s includes,
    the roots its manifests and conftest files declare, the indexed paths, and the module
    specifiers `path` writes (`FileFacts.specs`)."""
    return _RESOLVERS[grammar](
        path, spec, includes.get(path, frozenset()), roots.get(path, ()), indexed, written
    )


def resolver(
    includes: Mapping[str, frozenset[str]],
    roots: Mapping[str, tuple[str, ...]],
    indexed: Set[str],
    facts: Mapping[str, FileFacts],
) -> Resolver:
    """`resolve_spec` over one plan's index facts and the facts of the files it read, run
    once per (path, specifier)."""
    memo: dict[tuple[str, str], Resolved] = {}

    def resolve(path: str, spec: str, grammar: str) -> Resolved:
        if (got := memo.get((path, spec))) is None:
            ff = facts.get(path)
            written = ff.specs if ff is not None else ()
            got = memo[path, spec] = resolve_spec(
                path, spec, grammar, includes, roots, indexed, written
            )
        return got

    return resolve


def _through(v: Variable, receiver: str, grammar: str) -> list[tuple[str, list[str]]]:
    """For each import of `v`, the root variable of a dotted receiver: the module the
    import statement imports, and the receiver's names past it, each read as an
    attribute of the module before it; none when the receiver is no module path. In
    TypeScript and JavaScript, only a namespace import's own name is a module."""
    root, _, rest = receiver.partition(".")
    if root != v.name or not DOTTED_NAME.fullmatch(receiver):
        return []
    tail = rest.split(".") if rest else []
    if is_script(grammar):
        found = [imp.module_spec for imp in v.imports if imp.kind == "namespace_import"]
        return [] if tail else [(spec, []) for spec in found]
    out = []
    for imp in v.imports:
        if imp.kind == "import":  # `import a.b` binds `a`, imports `a.b`, and reaches `a.c`
            parts, written = receiver.split("."), imp.module_spec.split(".")
            k = 1  # both start with the name the import binds
            while k < min(len(parts), len(written)) and parts[k] == written[k]:
                k += 1
            out.append((".".join(parts[:k]), parts[k:]))
        else:
            out.append((imp.module_spec, [imp.imported, *tail] if imp.imported else tail))
    return out


def receiver_specs(v: Variable, receiver: str, grammar: str) -> list[str]:
    """The module a dotted receiver of a `grammar` file names through each import of its
    root variable `v`: `pm.sub` with `import pkg.models as pm` is `pkg.models.sub`; none
    when it is no module path."""
    return [
        join_spec(m, ".".join(names)) if names else m for m, names in _through(v, receiver, grammar)
    ]


class ModuleAttr(NamedTuple):
    """A name of a module receiver read as an attribute of a repository module."""

    path: str  # the module's file
    name: str
    rest: str  # the receiver's names from this one on


def module_attrs(
    path: str, grammar: str, v: Variable, receiver: str, resolve: Resolver
) -> list[ModuleAttr]:
    """Each name of a dotted receiver in `path` that an import of its root variable `v`
    reads as an attribute of a repository module rather than imports: `models` of
    `from pkg import models`, and of `pkg.models` after `import pkg`, from
    `pkg/__init__.py`. The read takes what that module binds under the name before its
    submodule (`from .db import models` beside `pkg/models.py`), so the submodule is
    the receiver only where nothing may hold the name (`may_hold`); `import pkg.models`
    imports the submodule and binds it as the attribute after the package's module
    ran."""
    out = []
    for module, names in _through(v, receiver, grammar):
        for j, name in enumerate(names):
            r = resolve(path, module, grammar)
            if r.kind == "path":
                out.append(ModuleAttr(r.path, name, ".".join(names[j:])))
            module = join_spec(module, name)
    return out


def may_hold(a: ModuleAttr, facts: Mapping[str, FileFacts]) -> bool:
    """Whether the module of `a.path` may hold an object of the attribute's name other
    than its submodule: it was not read cleanly for that name and `__getattr__`, it
    binds either at module scope, or something facts do not read may bind any name
    there (a star import, or code that may bind a name by a computed one:
    `Scope.dynamic`)."""
    ff = facts.get(a.path)
    if ff is None or ff.status != "ok" or ff.has_error or not {a.name, GETATTR} <= {*ff.names}:
        return True
    return (
        bool(ff.star_specs)
        or ff.scopes[0].dynamic
        or any(v.scope == 0 and v.name in (a.name, GETATTR) for v in ff.variables)
    )


def _imports_name(v: Variable, name: str) -> bool:
    """Every import of `v` imports `name` from its module, under any local name."""
    return bool(v.imports) and all(imp.imported == name for imp in v.imports)


def imported_only(v: Variable) -> bool:
    """Whether every binding of `v` is an import."""
    return len(v.decls) == len(v.imports)


def binds_unseen(path: str, ff: FileFacts, resolve: Resolver, paths: Set[str]) -> bool:
    """Whether what facts do not read may bind any name at module scope in `path`, after
    the file's own binding of it: a star import of a module outside `paths`, since facts
    see neither its `__all__` nor what it sets through `globals()`, or the file's own code
    that may bind a name by a computed one (`Scope.dynamic`: `exec`, `setattr`,
    `globals()`)."""
    return ff.scopes[0].dynamic or any(
        resolve(path, s, ff.grammar).path not in paths for s in star_binds(ff)
    )


# A JavaScript file and the declaration files beside it that type it are twins.
_SCRIPT_EXTS = (".js", ".mjs", ".cjs", ".jsx")
_DECLARATION_EXTS = (".d.ts", ".d.mts", ".d.cts")


def _twins(path: str) -> tuple[str, ...]:
    """The files beside `path` that describe its module or that it describes: a Python
    module's stub and a stub's module; a JavaScript file's declaration files and a
    declaration file's JavaScript files (`x.js`, `x.mjs`, `x.cjs` or `x.jsx`, and
    `x.d.ts`, `x.d.mts` or `x.d.cts`)."""
    if path.endswith(".pyi"):
        return (path[:-1],)
    if path.endswith(".py"):
        return (f"{path}i",)
    for exts, others in ((_DECLARATION_EXTS, _SCRIPT_EXTS), (_SCRIPT_EXTS, _DECLARATION_EXTS)):
        for ext in exts:
            if path.endswith(ext):
                return tuple(path[: -len(ext)] + other for other in others)
    return ()


def _may_export(name: str, r: Resolved, facts: Mapping[str, FileFacts]) -> bool:
    """Whether the module an import names may hand out a binding of `name` other than
    through its `__getattr__`: one that is no repository file, was not read or did not
    parse, binds the name at module scope, or has star imports."""
    ff = facts.get(r.path) if r.kind == "path" else None
    return (
        ff is None
        or ff.status != "ok"
        or bool(ff.star_specs)
        or any(v.scope == 0 and v.name == name for v in ff.variables)
    )


@dataclass(slots=True)
class _Growth:
    """The module set as its rounds grow it."""

    paths: set[str]  # the files that define or re-export the name
    marked: set[tuple[str, int]] = field(default_factory=set)  # imports of the target
    aliases: set[tuple[str, int]] = field(default_factory=set)  # under another name
    reexports: set[tuple[str, int]] = field(default_factory=set)  # `export {X} from`
    stars: set[str] = field(default_factory=set)  # files with a star import of `paths`


def module_set(
    name: str,
    decls: Set[tuple[str, int]],
    facts: Mapping[str, FileFacts],
    resolve: Resolver,
    followed: Set[str] = frozenset(),
    *,
    indexed: Set[str],
    barrels: bool = False,
) -> ModuleSet:
    """The files that define or re-export `name`, and the import variables, at module or
    function scope, whose every binding is an import of it from one of them. `decls` holds
    the (path, occ index) of the name's declaration tokens: a module target's own
    (`Placement.decls`), or its owner class's for a member target (`Placement.owner_decls`);
    their files start the set when the set can trace them and their module exports them
    under the name (`_traced`, which reads their twins among the `indexed` paths).
    Imports resolve with `resolve`, the plan's one `resolver`. `facts` holds the parsed
    candidates and the files followed so far (`followed`, read or not); an import whose
    file is not in `facts` asks for it in `follow`, up to MAX_FOLLOW files a plan, and is
    unbound until it is read, or past that cap. Rounds run until one adds no file: the
    sets only grow, so there are at most as many rounds as files. The caller's rounds of
    reading `follow` and calling again are bounded apart (MODULE_ROUNDS). With `barrels`,
    `follow` also asks for the modules a JavaScript barrel or file of the set re-exports
    through its `export *` lines outside the set, after the imports, and in turn for the
    ones a module read so re-exports (`_pending`): the shadowing check reads whether one
    of them exports the new name (`conflicts._star_walks`)."""
    defs, untraced, twins = _traced(name, decls, facts, resolve, indexed)
    g = _Growth(defs - untraced)
    parsed = [(path, ff) for path, ff in sorted(facts.items()) if ff.status == "ok"]
    grown = True
    while grown:
        size = len(g.paths)
        for path, ff in parsed:
            _grow(name, path, ff, resolve, g)
        grown = len(g.paths) > size
    reads = _Follow(facts, followed)
    unbound, sites, lost = _pending(name, parsed, resolve, g, reads, untraced)
    if barrels:  # after the imports, which `follow` reads first
        for path in sorted(g.stars | g.paths):
            ff = facts[path]
            if exports_by_name(ff):
                stars = _resolved(resolve, path, ff, ff.star_specs)
                reads.ask(r for r in stars if r.path not in g.paths)
    return ModuleSet(
        paths=frozenset(g.paths),
        defs=frozenset(defs),
        star_paths=frozenset(g.stars),
        import_vars=frozenset(g.marked),
        aliases=frozenset(g.aliases),
        reexports=frozenset(g.reexports),
        unbound_vars=frozenset(unbound),
        unbound_sites=frozenset(sites),
        lost=frozenset(lost),
        lost_twins=frozenset(twins - g.paths),
        follow=tuple((p, tuple(sorted(names))) for p, names in sorted(reads.follow.items())),
    )


def _traced(
    name: str,
    decls: Set[tuple[str, int]],
    facts: Mapping[str, FileFacts],
    resolve: Resolver,
    indexed: Set[str],
) -> tuple[set[str], set[str], set[str]]:
    """(the definition files whose binding of the name the set traces; the files it
    loses; the twins it loses). A definition file is lost when its importers may read
    another object under the name: its module-scope binding of the name has a token
    beside the declarations (`Foo = wrap(Foo)`, a try/except fallback import, `del Foo`,
    a `global Foo` assignment in a function), it has none, or something facts do not
    read may bind it (`binds_unseen`); and, its binding traced, when its TypeScript or
    JavaScript module does not export it under the name (`_exports_own`). A twin of a
    definition file (`_twins`: a stub, or a JavaScript file's declaration file) is
    traced only through declaration tokens of its own, which a stub the caller folds
    into the target holds; without them it is lost, since nothing proves what the twin,
    or the module it describes, binds under the name, and what it declares under the
    name keeps it. A declaration file is lost with an indexed JavaScript twin it loses:
    its importers run that file."""
    tokens: dict[str, set[int]] = {}
    for path, i in decls:
        tokens.setdefault(path, set()).add(i)
    defs: set[str] = set()
    twins = {t for d in tokens for t in _twins(d) if t not in tokens}
    lost = set(twins)
    for path, mine in tokens.items():
        ff = facts[path]
        own = [v for v in ff.variables if v.scope == 0 and v.name == name]
        alone = bool(own) and all(mine.issuperset(v.decls) for v in own)
        if alone and not binds_unseen(path, ff, resolve, tokens.keys()):
            defs.add(path)
            if not _exports_own(name, path, ff, own, resolve, tokens.keys()):
                lost.add(path)
        else:
            lost.add(path)
    runs = {
        d
        for d in defs
        if d.endswith(_DECLARATION_EXTS) and any(t in lost and t in indexed for t in _twins(d))
    }
    return defs - runs, lost | runs, twins


def _exports_own(
    name: str,
    path: str,
    ff: FileFacts,
    own: Iterable[Variable],
    resolve: Resolver,
    paths: Set[str],
) -> bool:
    """Whether the module of a definition file exports its own binding of `name`, `own`,
    under the name: always for Python; for TypeScript or JavaScript, when one of `own`
    is exported by its name (`_exported`) and no other export of the name stands beside
    it (`_exports_other`, given the definition files `paths`). A declaration that no
    `export` names exports nothing, and an `export * from` beside it hands out another
    module's binding of the name."""
    if not exports_by_name(ff):
        return True

    def into(spec: str) -> bool:
        return resolve(path, spec, ff.grammar).path in paths

    return any(_exported(ff, v) for v in own) and not any(
        _exports_other(o, name, into) for o in ff.occs
    )


def _grow(name: str, path: str, ff: FileFacts, resolve: Resolver, g: _Growth) -> None:
    """One round over one file: mark its imports of the target, by name or under an
    alias, and add it to `g.paths` when it re-exports the target (a Python module-level
    import of the name always does). Every import of a variable must reach the set, and
    a variable is marked, or taken as an alias, only when every binding of it is an
    import: a class or an assignment that binds it too (`class Foo(Foo)`,
    `Foo = wrap(Foo)`) may leave another object. A file whose star import reaches the
    set goes to `g.stars`, and to `g.paths` unless it binds the name itself or, in
    JavaScript, exports another binding under it (`_exports_other`). Which binding of
    the name a module ends with depends on its statements' order, so a module-level
    import of the target is marked, or taken as an alias, and a star import of it
    re-exported, only when nothing facts do not read may bind the name there
    (`binds_unseen`). An unmarked import is left to `_pending`, and its file is lost to
    its importers."""
    alone = not binds_unseen(path, ff, resolve, g.paths)

    def into(spec: str) -> bool:
        return resolve(path, spec, ff.grammar).path in g.paths

    for v in ff.variables:
        key = (path, v.id)
        if key in g.marked or key in g.aliases or not _imports_name(v, name):
            continue
        if not imported_only(v) or not all(into(imp.module_spec) for imp in v.imports):
            continue
        if v.scope == 0 and not alone:
            continue
        # a class-body import binds a class attribute, read through `self` or the class,
        # which no import resolution follows
        if ff.scopes[v.scope].kind == "class":
            continue
        if v.name != name:
            g.aliases.add(key)
        else:
            g.marked.add(key)
            if _exported(ff, v):
                g.paths.add(path)
    for i, o in enumerate(ff.occs):
        if o.role == "reexport_spec" and o.name == name and into(o.spec):
            g.reexports.add((path, i))
            g.paths.add(path)
    if any(map(into, ff.star_specs)):
        g.stars.add(path)
        own = any(
            v.scope == 0 and v.name == name and (path, v.id) not in g.marked for v in ff.variables
        ) or (exports_by_name(ff) and any(_exports_other(o, name, into) for o in ff.occs))
        if alone and not own:
            g.paths.add(path)


def _exports_other(o: Occ, name: str, into: Callable[[str], bool]) -> bool:
    """Whether `o` is an export of `name` that binds no variable and the set does not
    trace to the target: `export { Foo } from` a module outside it, `export { X as Foo }`
    or `export * as Foo from`. An explicit export beats an `export *` of the name."""
    if o.name != name:
        return False
    return (o.role == "reexport_spec" and not into(o.spec)) or (
        o.role == "key" and o.spec == "export"
    )


def _exported(ff: FileFacts, v: Variable) -> bool:
    """Whether an import of `ff`'s module by `v`'s name reaches its variable `v`: a
    Python module-level binding always does, a JavaScript one when an `export` statement
    declares it (`Variable.exported`) or an `export` names it under its own name."""
    return v.scope == 0 and (
        not exports_by_name(ff)
        or v.exported
        or any(o.role == "export_spec" and o.var == v.id and not o.spec for o in ff.occs)
    )


@dataclass(slots=True)
class _Follow:
    """The files the module set has read, and the indexed files it asks for."""

    facts: Mapping[str, FileFacts]
    followed: Set[str]  # the files followed so far, read or not
    # the files asked for, with the names besides the set's to read them for
    follow: dict[str, set[str]] = field(default_factory=dict)

    def ask(self, found: Iterable[Resolved]) -> None:
        """Ask for each file `found` names that is not read."""
        for r in found:
            if r.kind == "path":
                self._want(r.path, ())

    def ask_attrs(self, attrs: Iterable[ModuleAttr]) -> None:
        """Ask for each module `attrs` reads through that was not read for the
        attribute's name and `__getattr__` (`may_hold`)."""
        for a in attrs:
            self._want(a.path, (a.name, GETATTR))

    def _want(self, path: str, names: tuple[str, ...]) -> None:
        """Ask for `path` unless it was read for `names`, or followed and not read, up to
        MAX_FOLLOW files a plan."""
        ff = self.facts.get(path)
        if ff is not None and (ff.status != "ok" or {*names} <= {*ff.names}):
            return
        if ff is None and path in self.followed:
            return
        asked = path in self.follow or path in self.followed
        if asked or len({*self.followed, *self.follow}) < MAX_FOLLOW:
            self.follow.setdefault(path, set()).update(names)

    def all_read(self, found: list[Resolved]) -> bool:
        """Whether every file `found` names was read and parsed."""
        facts = self.facts
        return all(
            r.path in facts and facts[r.path].status == "ok" for r in found if r.kind == "path"
        )


def _resolved(resolve: Resolver, path: str, ff: FileFacts, specs: Iterable[str]) -> list[Resolved]:
    return [resolve(path, s, ff.grammar) for s in specs]


def _pending(
    name: str,
    parsed: list[tuple[str, FileFacts]],
    resolve: Resolver,
    g: _Growth,
    reads: _Follow,
    untraced: set[str],
) -> tuple[set[tuple[str, int]], set[tuple[str, int]], set[str]]:
    """(unbound import variables, unbound sites, lost files), asking `reads` for the
    files they need. An import of the name whose module resolves to a file not parsed
    yet asks for it, and is unbound until it is read, so that a caller's last round
    leaves no import of the target unrenamed and unlisted; one that resolves to no file,
    to a file that was followed and not read, to one that did not parse, to one past the
    follow cap, to a lost file, or to a file that may hand out the name only from a
    module `__getattr__` (`_getattr_only`) is unbound too, and so is a variable that
    only some of its imports bind to the target, or that `_grow` left unmarked: beside a
    star import of a module outside the set, bound other than by imports, or bound in a
    class body, whose reads go through `self` or the class. A file
    outside the set is lost when what it exports under the name cannot be traced: it is
    a definition file the set cannot trace (`untraced`), a star import of it reaches the
    set, its own module-level import of the name is unbound, or a star import of it
    names a lost file or one the import cannot be traced through. The modules a file
    outside the set and not lost star-imports are followed: a chain of barrels
    re-exports through files without the name. `parsed` holds the files of `reads.facts`
    that parsed, by path."""
    unbound: set[tuple[str, int]] = set()
    lost = (g.stars - g.paths) | untraced
    read: list[_Read] = []
    for path, ff in parsed:
        for v in ff.variables:
            mine = [imp.module_spec for imp in v.imports if imp.imported == name]
            if v.name != name or not mine or (path, v.id) in g.marked:
                continue
            found = _resolved(resolve, path, ff, mine)
            reads.ask(found)
            exporter = path if path not in g.paths and _exported(ff, v) else ""
            if (
                not reads.all_read(found)
                or any(r.kind == "unbound" or r.path in g.paths for r in found)
                or _getattr_only(name, path, ff, mine, found, resolve, reads.facts)
            ):
                unbound.add((path, v.id))
                if exporter:
                    lost.add(exporter)
            else:
                read.append(_Read((path, v.id), exporter, found))
    # each file outside the set with what its star imports and its re-exports of the name
    # (`export { Foo } from`) name, when it is not lost
    stars: list[tuple[str, list[Resolved]]] = []
    for path, ff in parsed:
        if path in g.paths or path in lost:
            continue
        specs = [o.spec for o in ff.occs if o.role == "reexport_spec" and o.name == name]
        if not (specs := [*ff.star_specs, *specs]):
            continue
        found = _resolved(resolve, path, ff, specs)
        reads.ask(found)
        if not reads.all_read(found) or any(r.kind == "unbound" for r in found):
            lost.add(path)
        else:
            stars.append((path, found))
    _spread(lost, unbound, read, stars)
    return unbound, _unbound_sites(name, parsed, resolve, g, lost, reads), lost


def _getattr_only(
    name: str,
    path: str,
    ff: FileFacts,
    specs: list[str],
    found: list[Resolved],
    resolve: Resolver,
    facts: Mapping[str, FileFacts],
) -> bool:
    """Whether the name, read from one of the modules `specs` names in `path` (`found`),
    reaches a parsed repository file that binds no module-level variable of the name,
    has no star import and has no submodule of the name: the read then finds the
    module's `__getattr__` (PEP 562), which may return the target, or fails. A
    JavaScript module has none."""
    return not is_script(ff.grammar) and any(
        r.kind == "path"
        and not _may_export(name, r, facts)
        and resolve(path, join_spec(spec, name), ff.grammar).kind != "path"
        for spec, r in zip(specs, found, strict=True)
    )


def _unbound_sites(
    name: str,
    parsed: list[tuple[str, FileFacts]],
    resolve: Resolver,
    g: _Growth,
    lost: set[str],
    reads: _Follow,
) -> set[tuple[str, int]]:
    """(path, occ index) of each aliased import of the name and each module receiver of
    it whose module is outside the set and unbound, not read, did not parse, lost, or
    may hand out the name only from its `__getattr__` (`_getattr_only`), and of each
    module receiver outside the set that a repository module may hold a module of the
    set under the name of: `models` of `from pkg import models`, or `pkg.models` of
    `import pkg`, is what `pkg/__init__.py` binds under that name first, with
    `pkg/models.py` or without it, and `from .db import models` binds a module of the
    set there; the receiver's names from the attribute on then end that module's name
    (`may_hold`). Their modules are asked for as an import's are; for a receiver into
    the set, each module it reads an attribute of, which `certain` proves."""
    sites: set[tuple[str, int]] = set()
    for path, ff in parsed:
        for i, o in enumerate(ff.occs):
            if o.name != name:
                continue
            member = o.role == "member" and o.receiver_var >= 0
            root = ff.variables[o.receiver_var] if member else None
            attrs: list[ModuleAttr] = []
            if o.role in ("import_spec", "reexport_spec") and o.spec:
                specs = [o.spec]
            elif root is not None:
                specs = receiver_specs(root, o.receiver, ff.grammar)
                attrs = module_attrs(path, ff.grammar, root, o.receiver, resolve)
            else:
                continue
            got = _resolved(resolve, path, ff, specs)
            if any(r.path in g.paths for r in got):
                reads.ask_attrs(attrs)
                continue
            held = [a for a in attrs if any(names_module(m, a.rest) for m in g.paths)]
            reads.ask(got)
            reads.ask_attrs(held)
            if (
                not reads.all_read(got)
                or any(r.kind == "unbound" or r.path in lost for r in got)
                or _getattr_only(name, path, ff, specs, got, resolve, reads.facts)
                or any(may_hold(a, reads.facts) for a in held)
            ):
                sites.add((path, i))
    return sites


class _Read(NamedTuple):
    """An import of the name whose modules are read and outside the set: unbound once one
    of them is lost."""

    var: tuple[str, int]  # (path, variable id)
    exporter: str  # its file, when an import of that file reaches it; '' otherwise
    found: list[Resolved]  # the files its imports name


def _spread(
    lost: set[str],
    unbound: set[tuple[str, int]],
    read: list[_Read],
    stars: list[tuple[str, list[Resolved]]],
) -> None:
    """Grow `lost` to its fixpoint, through chains of any length: an import that names a
    lost file is unbound, and its file, when it re-exports it, is lost; so is a file of
    `stars` whose star import names a lost file."""
    grown = True
    while grown:
        size = len(lost)
        for var, exporter, found in read:
            if var not in unbound and any(x.path in lost for x in found):
                unbound.add(var)
                if exporter:
                    lost.add(exporter)
        lost.update(path for path, found in stars if any(x.path in lost for x in found))
        grown = len(lost) > size
