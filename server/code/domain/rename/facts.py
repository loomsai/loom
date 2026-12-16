"""A rename plan's facts about one file (Pass A): every occurrence of the searched names
with its syntactic role, the scope its lookup starts in and the variable it resolves to;
the scopes and variables those need; and the text of each line a site shows. Pass B
(`bind`) and the shadowing checks read them, and a cache shares them across requests
by blob id. Pure: the parse tree arrives as an argument, and the grammar's language
module (`py_scopes`, `js_scopes`) supplies the rules.

Lines are 1-based and columns 0-based byte offsets within the line.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple, Protocol

from server.code.domain.extract.treesitter import node_text
from server.code.domain.identifiers import word_starts
from server.code.domain.rename.limits import MAX_RECEIVER_ROOTS

FACTS_VERSION = 3  # bump when a walker's output changes: cached facts key on it

ScopeKind = Literal[
    "module", "class", "function", "comprehension", "generator", "annotation", "block", "object"
]
VarKind = Literal[
    "def", "class", "param", "assign", "for", "with", "except", "walrus", "case", "del",
    "import", "import_alias", "from_import", "default_import", "namespace_import",
    "let", "const", "var", "catch", "type", "interface", "enum", "namespace", "member",
    "enum_member",
]  # fmt: skip
Role = Literal[
    "decl", "ref", "type_ref", "member", "import_spec", "export_spec", "reexport_spec",
    "key", "shorthand", "pattern", "kwarg", "string_exact", "string_dotted",
    "string_annotation", "type_name", "string", "comment", "jsx_text", "all_entry",
    "fixture_mark", "commonjs", "label", "text",
]  # fmt: skip
Status = Literal["ok", "parse_failed", "not_utf8", "too_large"]

# Roles that read or write a name and so resolve to a variable. `shorthand` is `{ Foo }`
# in an object literal; `pattern` is one in an assignment's pattern, which reads the
# member Foo of the value and writes the variable Foo.
RESOLVED = frozenset({"ref", "type_ref", "shorthand", "pattern", "export_spec"})
# Roles whose `Occ.spec` the language's `import_spec` gives.
SPEC_ROLES = frozenset({"import_spec", "reexport_spec", "export_spec", "key"})
# Per namespace a read is in (`Language.space`), the namespaces of the bindings it finds:
# a TypeScript type, a value, or both (''). A member's binding (`member`) answers no read.
_SEEN_BY = {
    "": frozenset({"", "type", "value"}),
    "type": frozenset({"", "type"}),
    "value": frozenset({"", "value"}),
}
# TypeScript and JavaScript: the grammars whose names cross into each other's files, and
# the component files whose script may import or re-export them, which no plan parses.
SCRIPT_GRAMMARS = frozenset({"typescript", "tsx", "javascript"})
COMPONENT_SUFFIXES = (".vue", ".svelte", ".astro", ".mdx")
# Receiver roots that name the enclosing method's object, never a variable to look up.
RECEIVER_WORDS = frozenset({"self", "cls", "this", "super"})
# Calls that import a module by a computed name: what they return has unknown members.
DYNAMIC_IMPORTS = frozenset({"importlib.import_module", "import_module", "__import__"})
# Class attributes that list the names of the class's attributes in strings.
ATTRIBUTE_LISTS = frozenset({"__slots__", "__match_args__"})
LINE_TEXT_BYTES = 160
ROOT_UNREAD = -2  # Occ.receiver_var of a root past MAX_RECEIVER_ROOTS: bindings not read
ROOT_FREE = -3  # Occ.receiver_var of a root no binding reaches: a builtin, or a star import's
# A name, or a dotted path of names, as written: `Foo`, `pkg.models.Foo`.
DOTTED_NAME = re.compile(r"[^\W\d]\w*(?:\.[^\W\d]\w*)*")
# Builtin classes a receiver's type may name: no file's binding of the name is looked up.
BUILTIN_TYPES = frozenset(
    {"str", "bytes", "int", "float", "bool", "list", "dict", "set", "frozenset", "tuple", "object"}
)


@dataclass(frozen=True, slots=True)
class Scope:
    id: int  # index in FileFacts.scopes; 0 is the module scope
    kind: ScopeKind
    parent: int  # -1 for the module scope
    start_byte: int
    end_byte: int
    line: int  # where the scope's node starts: a def's or class's own line
    owner: str  # class or function name; '' for any other scope
    owner_decl: int  # Occ index of the owner's name token; -1 when it is no searched name
    receiver: str  # a method's first parameter ('self', 'cls'); '' otherwise
    arrow: bool  # JS arrow function: `this` passes through
    # names bound by computed ones: JS `with` or a direct `eval(` inside; the module of a
    # Python file whose code may bind any name so (`py_scopes._dynamic`); or names that
    # merge into bindings outside the file: a TypeScript ambient module or augmentation
    # (`js_scopes._augments`). Each makes every occurrence in its file but one in a
    # comment a site.
    dynamic: bool
    bases: tuple[str, ...]  # class scopes: the bases as written
    fixture: bool  # Python: a function a pytest fixture decorator marks
    fixture_name: str = ""  # its decorator's `name=`, '' without one
    fixture_decl: int = -1  # Occ index of that `name=` text; -1 when it is no searched name


class Import(NamedTuple):
    """One import statement that binds a variable."""

    kind: VarKind
    module_spec: str  # as written
    imported: str  # 'from m import X as Y' -> 'X'; '' for a module ('import a.b')
    decl: int  # Occ index of its binding token


@dataclass(frozen=True, slots=True)
class Variable:
    id: int
    name: str
    scope: int  # the scope it binds in, after `global` and `nonlocal`
    kinds: tuple[VarKind, ...]  # the kind of each binding token in `decls`, in order
    decls: tuple[int, ...]  # Occ indexes of its binding tokens
    # Each import that binds it, in source order: a try/except fallback binds one name
    # from two modules.
    imports: tuple[Import, ...]
    value_type: str  # receiver typing: the callee of `x = C(...)`, or the annotation `x: C`
    dynamic_module: bool  # bound from importlib.import_module / __import__
    type_only: bool  # TS: an interface, a type alias or a type parameter
    value_only: bool  # TS: let/const/var/function/param/catch
    # TS/JS: a binding token stands in an `export` statement that exports it under its
    # name (`export class Foo`, not `export default class Foo`)
    exported: bool


@dataclass(frozen=True, slots=True)
class Occ:
    line: int
    col: int
    end_col: int
    name: str  # the searched name it is (old, new, the owner, or a receiver root)
    role: Role
    scope: int  # the scope its lookup starts in
    var: int  # Variable id it binds or resolves to; -1 when free or no name use
    receiver: str  # member: the object as written; kwarg: the callee
    receiver_var: int  # Variable id of the receiver's root name; -1 none; ROOT_FREE; ROOT_UNREAD
    call: bool  # the callee of a call
    # strings: the callee of the closest call, the subscripted value, or the attribute of
    # ATTRIBUTE_LISTS a class body lists it in; member: the callee when the receiver is a
    # call ('Owner' of `Owner().x`)
    call_name: str
    # import_spec and reexport_spec: the module; export_spec: the public name an alias
    # gives it (`B` of `export { A as B }`), or ''; key: `export` for the public name an
    # export gives; string_dotted: the path before the name; string_annotation: the whole
    # annotation; type_name (the first argument of `namedtuple(...)` and other calls that
    # make a type): the name the call's value is assigned to, or ''
    spec: str
    # the other values `var`, or a member's `receiver_var`, may take: in an annotation, its
    # answer by position, which an eager evaluation reads, when its late one differs; in a
    # loop, its answer through a class or module binding later in the loop
    # (`Language.loop_end`); and past a class or module binding that may leave the name
    # unbound (`Language.conditional`), what the read finds beyond it. Free (-1, ROOT_FREE
    # for a root) only where a star import or a builtin may answer.
    also: tuple[int, ...] = ()
    # a `ref` that is a JSX element's tag (`Card` of `<Card />`): renamed to a name that
    # starts with a lowercase letter, it would name an element by a string (`intrinsic`)
    tag: bool = False


@dataclass(frozen=True, slots=True)
class FileFacts:
    path: str
    blob: str
    grammar: str
    names: tuple[str, ...]
    status: Status
    has_error: bool  # the parse holds syntax errors
    scopes: tuple[Scope, ...]
    variables: tuple[Variable, ...]
    occs: tuple[Occ, ...]  # sorted by (line, col)
    star_specs: tuple[str, ...]  # module-scope star imports, as written
    # every module specifier the file may write, whatever it imports; none in Python
    # (`Language.module_specs`)
    specs: tuple[str, ...]
    # (line, stripped text up to LINE_TEXT_BYTES) per occurrence line, sorted: a tuple,
    # since one FileFacts is shared across requests
    line_text: tuple[tuple[int, str], ...]

    def weight(self) -> int:
        """Bytes it holds, near enough for a cache's `maxweight`."""
        text = sum(len(t) for _, t in self.line_text) + sum(len(s) for s in self.specs)
        return 512 + 96 * len(self.occs) + 64 * len(self.variables) + text


class Binding(NamedTuple):
    """What one binding token says about the variable it binds."""

    module_spec: str = ""  # an import: the module specifier as written
    imported: str = ""  # 'from m import X as Y' -> 'X'
    value_type: str = ""  # the callee of `x = C(...)`, or the annotation `x: C`
    dynamic_module: bool = False  # bound from importlib.import_module / __import__
    exported: bool = False  # as `Variable.exported`


class ScopeInfo(NamedTuple):
    """What a scope node says about its scope, as `Scope` holds it."""

    kind: ScopeKind
    owner: Any = None  # a class's or function's name node; None for any other scope
    receiver: str = ""  # a method's first parameter
    arrow: bool = False  # JS arrow function
    dynamic: bool = False  # as `Scope.dynamic`
    bases: tuple[str, ...] = ()  # a class's bases as written
    fixture: bool = False  # Python: a function a pytest fixture decorator marks
    fixture_name: Any = None  # the node of the text of its decorator's `name=` string


class TextMatch(NamedTuple):
    """What a match that is no identifier token says, as its `Occ` holds it: inside a
    string, a comment or other text."""

    role: Role
    call_name: str = ""
    spec: str = ""


class Language(Protocol):
    """A grammar's rules, as `py_scopes` implements them for Python."""

    @property
    def IDENT_TYPES(self) -> frozenset[str]: ...
    @property
    def BUILTINS(self) -> frozenset[str]: ...
    @property
    def ELEMENT_TAGS(self) -> frozenset[str]: ...
    def enclosing(self, node: Any) -> Any: ...
    def scope_info(self, node: Any, source: bytes) -> ScopeInfo: ...
    def role(self, node: Any) -> tuple[Role, VarKind | None]: ...
    def space(self, role: Role, kind: VarKind | None) -> str: ...
    def redirect(self, node: Any) -> str: ...
    def is_call(self, node: Any, role: Role) -> bool: ...
    def receiver(self, node: Any, role: Role, source: bytes) -> tuple[str, str, str]: ...
    def in_annotation(self, node: Any) -> bool: ...
    def loop_end(self, node: Any) -> int: ...
    def scope_head(self, node: Any) -> Any: ...
    def import_spec(self, node: Any, source: bytes) -> str: ...
    def binding(self, node: Any, kind: VarKind, source: bytes) -> Binding: ...
    def bound_at(self, node: Any, kind: VarKind) -> int: ...
    def conditional(self, node: Any, kind: VarKind) -> bool: ...
    def literal(self, node: Any, name: str, source: bytes, start: int) -> TextMatch: ...
    def star_imports(self, root: Any, source: bytes) -> tuple[str, ...]: ...
    def module_specs(self, source: bytes) -> tuple[str, ...]: ...
    def resolve(
        self,
        name: str,
        chain: Sequence[Scope],
        find: Callable[[int, str, int], int],
        redirected: Callable[[int, str], str],
        at: int,
    ) -> int: ...


def _language(grammar: str) -> Language:
    """The rules of `grammar`, imported on first use: the rule modules build this
    module's types."""
    from server.code.domain.rename import js_scopes, py_scopes

    languages: dict[str, Language] = {
        "python": py_scopes,
        "typescript": js_scopes,
        "tsx": js_scopes,
        "javascript": js_scopes,
    }
    return languages[grammar]


@dataclass(slots=True)
class _Raw:
    """An occurrence while the walk runs, at byte offsets."""

    b0: int
    b1: int
    name: str
    role: Role
    scope: int
    kind: VarKind | None = None
    space: str = ""  # the namespace it binds or reads in (`Language.space`)
    receiver: str = ""
    root: str = ""
    call: bool = False
    call_name: str = ""
    spec: str = ""
    binding: Binding = Binding()
    # a binding token: the byte from which a read in its class or module body sees it
    bound_at: int = 0
    conditional: bool = False  # a binding token that may leave its name unbound
    annotation: bool = False  # read in an annotation: it may name a later binding
    loop_end: int = 0  # a read in a loop: its end, before which a binding may answer it
    tag: bool = False  # a read that is a JSX element's tag


def failed_facts(
    path: str, blob: str, grammar: str, names: tuple[str, ...], status: Status
) -> FileFacts:
    """The facts of a file that could not be read: its status and nothing else."""
    return FileFacts(path, blob, grammar, names, status, False, (), (), (), (), (), ())


def file_facts(
    path: str, blob: str, grammar: str, source: bytes, tree: Any, names: tuple[str, ...]
) -> FileFacts:
    """Every occurrence of `names` in `source`, which `tree` is the parse of. `names`
    holds the old and new names, a member target's owner, whose bindings type receivers,
    and in the file of a subclass in the owner's family, the names of the family's
    classes. A class or def whose name, or a class whose bases, read one of them has its
    scope, so the family's subclasses show their bases and a fixture its `name=`, and a
    base that names a family class has its root's bindings. A file followed for a module
    target's re-exports holds the old and new names too, since shadowing reads a barrel's
    binding of the new name; one followed for a member target's owner holds the owner
    alone. A module a receiver reads an attribute of holds that name and `__getattr__`
    too (`ModuleSet.follow`).

    Three kinds of root are looked up for their bindings only: a receiver word a
    member's receiver starts from (`self`), whose bindings tell a method's receiver from
    a nested scope's own (`def cb(self)`, `method_of`); a member's other receiver roots
    (`pkg` of `pkg.models.Foo`); then the root of the class a binding types its variable
    with (`Other` of `x = Other()`), which tells this file's class from an imported one.
    Past MAX_RECEIVER_ROOTS roots of the last two kinds, a receiver through an unread
    root is unknown, and a variable typed by one is untyped."""
    names = tuple(dict.fromkeys(names))  # a member may share its owner's name
    walk = _Walk(_language(grammar), grammar, source, tree.root_node)
    for name in names:
        walk.find(name, bindings_only=False)
    found = dict.fromkeys(r.root for r in walk.raws if r.role == "member" and r.root)
    for word in [r for r in found if r in RECEIVER_WORDS and r not in names]:
        walk.find(word, bindings_only=True)
    roots = [r for r in found if r not in RECEIVER_WORDS and r not in names]
    for root in roots[:MAX_RECEIVER_ROOTS]:
        walk.find(root, bindings_only=True)
    typed = dict.fromkeys(r.binding.value_type.partition(".")[0] for r in walk.raws)
    seen = {"", *names, *found, *RECEIVER_WORDS, *BUILTIN_TYPES}
    types = [t for t in typed if t not in seen]
    room = max(0, MAX_RECEIVER_ROOTS - len(roots))
    for root in types[:room]:
        walk.find(root, bindings_only=True)
    unread = frozenset(roots[MAX_RECEIVER_ROOTS:] + types[room:])
    return walk.facts(path, blob, names, unread)


class _Walk:
    def __init__(self, lang: Language, grammar: str, source: bytes, root: Any) -> None:
        self.lang, self.grammar, self.source, self.root = lang, grammar, source, root
        self.raws: list[_Raw] = []
        self.redirects: dict[tuple[int, str], str] = {}
        self._scope_at: dict[tuple[int, int, int], int] = {}
        self._scopes: list[tuple[Any, int]] = []  # (node, parent id)
        self._scope(root)

    def _scope(self, node: Any) -> int:
        """The id of a scope node, numbering it and its enclosing scopes on first sight."""
        key = (node.start_byte, node.end_byte, node.kind_id)
        if (got := self._scope_at.get(key)) is None:
            parent = self._scope_of(node) if self._scopes else -1
            got = self._scope_at[key] = len(self._scopes)
            self._scopes.append((node, parent))
        return got

    def _scope_of(self, node: Any) -> int:
        """The id of the scope a lookup from `node` starts in."""
        scope = self.lang.enclosing(node)
        return self._scope(self.root if scope is None else scope)

    def find(self, name: str, *, bindings_only: bool) -> None:
        lang, source, size = self.lang, self.source, len(name.encode())
        for b0 in word_starts(source, name, self.grammar):
            b1 = b0 + size
            node = self.root.descendant_for_byte_range(b0, b1)
            if node.type in lang.IDENT_TYPES and (node.start_byte, node.end_byte) == (b0, b1):
                self._token(node, name, bindings_only=bindings_only)
            elif not bindings_only:
                m = lang.literal(node, name, source, b0)
                self.raws.append(
                    _Raw(
                        b0,
                        b1,
                        name,
                        m.role,
                        self._scope_of(node),
                        call_name=m.call_name,
                        spec=m.spec,
                    )
                )

    def _token(self, node: Any, name: str, *, bindings_only: bool) -> None:
        lang = self.lang
        role, kind = lang.role(node)
        if kind is None and (how := lang.redirect(node)):
            # `global x` moves the bindings of `x` in either pass
            self.redirects[(self._scope_of(node), name)] = how
        if bindings_only and kind is None:
            return
        if (head := lang.scope_head(node)) is not None:
            # a member target's family reads a subclass's bases, and `place` a fixture's
            # `name=`
            self._scope(head)
        raw = _Raw(node.start_byte, node.end_byte, name, role, self._scope_of(node), kind)
        raw.space = lang.space(role, kind)
        raw.call = lang.is_call(node, role)
        raw.tag = role == "ref" and node.parent.type in lang.ELEMENT_TAGS
        if kind is not None:
            raw.binding = lang.binding(node, kind, self.source)
            raw.bound_at = lang.bound_at(node, kind)
            raw.conditional = lang.conditional(node, kind)
        elif role in SPEC_ROLES:
            raw.spec = lang.import_spec(node, self.source)
        else:
            raw.annotation = lang.in_annotation(node)
            raw.loop_end = lang.loop_end(node)
        if role in ("member", "kwarg"):  # a pattern's shorthand binds and reads a member
            raw.receiver, raw.root, raw.call_name = lang.receiver(node, role, self.source)
        self.raws.append(raw)

    def facts(
        self, path: str, blob: str, names: tuple[str, ...], unread: frozenset[str]
    ) -> FileFacts:
        """The file's facts; `unread` holds the roots whose bindings were not read."""
        raws = sorted(self.raws, key=lambda r: r.b0)
        occ_at = {r.b0: i for i, r in enumerate(raws)}
        scopes = tuple(
            self._scope_row(i, node, parent, occ_at)
            for i, (node, parent) in enumerate(self._scopes)
        )
        binds = self._bindings(raws, scopes)
        variables = tuple(
            _variable(i, key, raws, idx, unread) for i, (key, idx) in enumerate(binds.items())
        )
        # (scope, name) -> (namespace, variable id, the byte its first binding takes
        # effect at) of each variable bound there
        var_of: dict[tuple[int, str], list[tuple[str, int, int]]] = {}
        for ((scope, name, space), idx), v in zip(binds.items(), variables, strict=True):
            at = min(raws[j].bound_at for j in idx)
            var_of.setdefault((scope, name), []).append((space, v.id, at))
        var_at = {i: v.id for v in variables for i in v.decls}
        star_specs = self.lang.star_imports(self.root, self.source)
        # the class and module variables a binding may leave unbound, or that a binding in
        # another scope (`global`, a walrus in a comprehension) binds only when it runs
        partial = frozenset(
            v.id
            for v in variables
            if scopes[v.scope].kind in ("class", "module")
            and any(raws[j].conditional or raws[j].scope != v.scope for j in v.decls)
        )

        def finder(space: str) -> Callable[[int, str, int], int]:
            """`find(scope, name, before)` for a read in `space`: the variable bound in
            `scope` that it sees, with a binding in effect at byte `before` unless that
            is -1."""
            seen = _SEEN_BY[space]

            def find(scope: int, name: str, before: int) -> int:
                for bound, vid, at in var_of.get((scope, name), ()):
                    if bound in seen and not 0 <= before < at:
                        return vid
                return -1

            return find

        def redirected(scope: int, name: str) -> str:
            return self.redirects.get((scope, name), "")

        def resolve(name: str, scope: int, at: int, skip: frozenset[int], space: str) -> int:
            find = finder(space)

            def past(s: int, n: str, before: int) -> int:
                return -1 if (got := find(s, n, before)) in skip else got

            look = past if skip else find
            return self.lang.resolve(
                name, lookup_chain(scopes, scope, self.grammar), look, redirected, at
            )

        def read(
            name: str, scope: int, at: int, late: bool, loop_end: int, space: str
        ) -> tuple[int, tuple[int, ...]]:
            """The variable a read of `name` in `space` at byte `at` resolves to, late in
            an annotation, and the others it may (`Occ.also`): by position in an
            annotation, and through a binding before `loop_end`, the end of a loop around
            it."""
            found = []
            for when in (-1, at) if late else (at, loop_end) if loop_end else (at,):
                skip: frozenset[int] = frozenset()
                while (got := resolve(name, scope, when, skip, space)) in partial:
                    found.append(got)
                    skip |= {got}
                found.append(got)
            free = (bool(star_specs) and not is_script(self.grammar)) or name in self.lang.BUILTINS
            also = (v for v in found[1:] if v != found[0] and (v >= 0 or free))
            return found[0], tuple(dict.fromkeys(also))

        newlines = [m.start() for m in re.finditer(b"\n", self.source)]
        root_space = self.lang.space("ref", None)  # a receiver's root is a value
        occs = tuple(
            _occ(r, i, var_at, read, newlines, unread, root_space) for i, r in enumerate(raws)
        )
        return FileFacts(
            path=path,
            blob=blob,
            grammar=self.grammar,
            names=names,
            status="ok",
            has_error=self.root.has_error,
            scopes=scopes,
            variables=variables,
            occs=occs,
            star_specs=star_specs,
            specs=self.lang.module_specs(self.source),
            line_text=_line_text(self.source, newlines, sorted({o.line for o in occs})),
        )

    def _scope_row(self, i: int, node: Any, parent: int, occ_at: Mapping[int, int]) -> Scope:
        """Scope `i`; `occ_at` maps an occurrence's first byte to its index."""
        info = self.lang.scope_info(node, self.source)
        owner, named = info.owner, info.fixture_name
        return Scope(
            id=i,
            kind=info.kind,
            parent=parent,
            start_byte=node.start_byte,
            end_byte=node.end_byte,
            line=node.start_point[0] + 1,
            owner="" if owner is None else node_text(owner, self.source),
            owner_decl=-1 if owner is None else occ_at.get(owner.start_byte, -1),
            receiver=info.receiver,
            arrow=info.arrow,
            dynamic=info.dynamic,
            bases=info.bases,
            fixture=info.fixture,
            fixture_name="" if named is None else node_text(named, self.source),
            fixture_decl=-1 if named is None else occ_at.get(named.start_byte, -1),
        )

    def _bindings(
        self, raws: list[_Raw], scopes: tuple[Scope, ...]
    ) -> dict[tuple[int, str, str], list[int]]:
        """(binding scope, name, namespace) -> the indexes of its binding tokens, in
        source order: a TypeScript type and a value of one name are two variables. A
        walrus binds outside its comprehensions; `global` moves a binding to the module,
        `nonlocal` to the nearest enclosing function that binds the name."""
        binds: dict[tuple[int, str, str], list[int]] = {}
        for i, r in enumerate(raws):
            if r.kind is None:
                continue
            s = r.scope
            while r.kind == "walrus" and scopes[s].kind in ("comprehension", "generator"):
                s = scopes[s].parent
            if self.redirects.get((s, r.name)) == "global":
                s = 0
            binds.setdefault((s, r.name, r.space), []).append(i)
        for s, name, space in [k for k in binds if self.redirects.get(k[:2]) == "nonlocal"]:
            outer = next(
                (
                    p.id
                    for p in chain(scopes, scopes[s].parent)
                    if p.kind == "function"
                    and (p.id, name, space) in binds
                    and not self.redirects.get((p.id, name))
                ),
                None,
            )
            if outer is not None:
                merged = binds[(outer, name, space)] + binds.pop((s, name, space))
                binds[(outer, name, space)] = sorted(merged)
        return dict(sorted(binds.items(), key=lambda kv: kv[1][0]))


def _variable(
    i: int,
    key: tuple[int, str, str],
    raws: Sequence[_Raw],
    idx: list[int],
    unread: frozenset[str],
) -> Variable:
    found = [(j, r.kind, r.binding) for j in idx if (r := raws[j]).kind is not None]
    # typed only when every binding gives the same type: after `x = Owner()`, a later
    # `x = []` or `for x in xs` leaves `x` untyped; so does a type whose root was not read
    types = {b.value_type for *_, b in found}
    value_type = types.pop() if len(types) == 1 else ""
    return Variable(
        id=i,
        name=key[1],
        scope=key[0],
        kinds=tuple(kind for _, kind, _ in found),
        decls=tuple(idx),
        imports=tuple(
            Import(kind, b.module_spec, b.imported, j) for j, kind, b in found if b.module_spec
        ),
        value_type="" if value_type.partition(".")[0] in unread else value_type,
        dynamic_module=any(b.dynamic_module for *_, b in found),
        type_only=key[2] == "type",
        value_only=key[2] == "value",
        exported=any(b.exported for *_, b in found),
    )


def _occ(
    r: _Raw,
    i: int,
    var_at: Mapping[int, int],
    read: Callable[[str, int, int, bool, int, str], tuple[int, tuple[int, ...]]],
    newlines: list[int],
    unread: frozenset[str],
    root_space: str,
) -> Occ:
    """The occurrence `r`, the `i`th by position; a receiver's root read in `root_space`."""
    line = bisect.bisect_right(newlines, r.b0) + 1
    col = r.b0 - (newlines[line - 2] + 1 if line > 1 else 0)
    var, receiver_var = -1, -1
    also: tuple[int, ...] = ()
    if r.kind is not None:
        var = var_at[i]
    elif r.role in RESOLVED or r.role == "commonjs":
        # a CommonJS site reads the name it exports or loads: one of a target variable
        # keeps the file's edits back
        var, also = read(r.name, r.scope, r.b0, r.annotation, r.loop_end, r.space)
    root = r.root if r.role == "member" else ""
    if root in unread:
        receiver_var = ROOT_UNREAD
    elif root:
        got, others = read(root, r.scope, r.b0, r.annotation, r.loop_end, root_space)
        receiver_var, also = (
            got if got >= 0 else ROOT_FREE,
            tuple(v if v >= 0 else ROOT_FREE for v in others),
        )
    return Occ(
        line=line,
        col=col,
        end_col=col + r.b1 - r.b0,
        name=r.name,
        role=r.role,
        scope=r.scope,
        var=var,
        receiver=r.receiver,
        receiver_var=receiver_var,
        call=r.call,
        call_name=r.call_name,
        spec=r.spec,
        also=also,
        tag=r.tag,
    )


def _line_text(source: bytes, newlines: list[int], lines: list[int]) -> tuple[tuple[int, str], ...]:
    out = []
    for line in lines:
        start = newlines[line - 2] + 1 if line > 1 else 0
        end = newlines[line - 1] if line <= len(newlines) else len(source)
        text = source[start:end].strip()
        if len(text) > LINE_TEXT_BYTES:  # cut at a character boundary
            out.append((line, text[:LINE_TEXT_BYTES].decode("utf-8", "ignore") + "…"))
        else:
            out.append((line, text.decode("utf-8", "replace")))
    return tuple(out)


def chain(scopes: Sequence[Scope], scope: int) -> list[Scope]:
    """`scope` and the scopes enclosing it, innermost first."""
    out = []
    while scope >= 0:
        out.append(scopes[scope])
        scope = scopes[scope].parent
    return out


def lookup_chain(scopes: Sequence[Scope], scope: int, grammar: str) -> list[Scope]:
    """The scopes a name read from `scope` is looked up in, innermost first. In Python,
    `chain` less the class bodies it cannot see: a class body is invisible to the scopes
    nested in it, except to the annotation scopes directly inside it (PEP 695). A
    TypeScript or JavaScript class body binds its members, which no read finds, and a
    class expression's name, which the whole body sees; an enum body its members, which
    a read inside it finds."""
    if is_script(grammar):
        return chain(scopes, scope)
    out = []
    sees_class = True  # every scope before is an annotation scope
    for s in chain(scopes, scope):
        if s.kind != "class" or sees_class:
            out.append(s)
        sees_class = sees_class and s.kind == "annotation"
    return out


def class_of(ff: FileFacts, method: Scope) -> Scope:
    """The class a method is defined in, past the annotation scope of its type
    parameters."""
    s = ff.scopes[method.parent]
    return ff.scopes[s.parent] if s.kind == "annotation" else s


def method_of(ff: FileFacts, o: Occ) -> Scope | None:
    """The method whose receiver `o`'s receiver is (`self.x` in a method taking `self`),
    read in the method's own body: a nested def or lambda between runs later, and its
    receiver may be another object, while a comprehension passes through. A Python
    receiver is a name, which must resolve to the method's own parameter and be bound
    nowhere else in the method (`for self in`, `self = other`). JS `this` passes through
    arrow functions only."""
    for s in chain(ff.scopes, o.scope):
        if s.receiver:
            if s.receiver != o.receiver:
                return None
            if is_script(ff.grammar):
                return s
            v = ff.variables[o.receiver_var] if o.receiver_var >= 0 else None
            return s if v is not None and v.scope == s.id and v.kinds == ("param",) else None
        if s.kind == "function" and not (s.arrow and o.receiver == "this"):
            return None
    return None


def function_of(ff: FileFacts, scope: int) -> Scope | None:
    """The innermost def or lambda around `scope`, `scope` included; None at module or
    class level."""
    return next((s for s in chain(ff.scopes, scope) if s.kind == "function"), None)


# (scope, name) -> the variables bound there (`variables_by_scope`)
Bindings = Mapping[tuple[int, str], tuple[Variable, ...]]


def variables_by_scope(ff: FileFacts) -> dict[tuple[int, str], tuple[Variable, ...]]:
    """(scope, name) -> the variables bound there: TypeScript keeps a type and a value
    of one name apart, Python never more than one."""
    out: dict[tuple[int, str], tuple[Variable, ...]] = {}
    for v in ff.variables:
        out[(v.scope, v.name)] = (*out.get((v.scope, v.name), ()), v)
    return out


def lexical(v: Variable) -> bool:
    """Whether a read of `v`'s name may find it: any binding but a member's, which only a
    receiver reaches; a TypeScript enum's member is read by its name inside the enum."""
    return "member" not in v.kinds


def is_script(grammar: str) -> bool:
    """Whether `grammar` is TypeScript's or JavaScript's (`SCRIPT_GRAMMARS`); a rename
    plan's other grammar is Python's."""
    return grammar in SCRIPT_GRAMMARS


def intrinsic(name: str) -> bool:
    """Whether a JSX tag of `name` names an element by a string (`<title>` is
    `createElement("title")`) rather than reading its variable: as Babel and TypeScript
    read a tag, it starts with a lowercase ASCII letter."""
    return "a" <= name[:1] <= "z"


def exports_by_name(ff: FileFacts) -> bool:
    """Whether `ff`'s module exports only what an `export` names, one binding per name: a
    TypeScript or JavaScript module. A Python module exports every module-level binding."""
    return is_script(ff.grammar)


def star_binds(ff: FileFacts) -> tuple[str, ...]:
    """The star imports that may bind any name at `ff`'s module scope: Python's
    `from m import *`. A JavaScript `export * from` re-exports its module's names and
    binds none in the file."""
    return () if is_script(ff.grammar) else ff.star_specs
