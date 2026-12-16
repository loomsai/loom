"""PHP: classes, interfaces, traits, enums, functions and methods, calls, `new`, `extends`,
`implements` and trait `use` as inherits, and `use` / `require` as includes.

Chunks and edges come from `lane_units`, not the stamped chunker and edge walker, so the
lane moves no stamp: a namespace gains its PHP rows by `loom code backfill --languages
php --embed`. The grammar is the HTML-aware one: the text around `<?php` blocks is read as
no code, and lines keep their place in the file. A namespace does not enter a qualified
name, which the file's dotted scope already keeps apart from another file's, nor does a
function body around a type or a function: PHP declares those globally. A name a `use …
as` declares binds the name it imports. PHP resolves function and class names whatever their
case; the lane binds them as written. The Laravel and Symfony routes a file registers or
declares are its facet rows (`php_routes`).
"""

from __future__ import annotations

import functools
import posixpath
from collections.abc import Iterator
from itertools import chain, islice
from typing import Any

from server.code.domain.extract import bounded_parse
from server.code.domain.extract.lane_tree import (
    KIND_FUNCTION,
    MAX_SIGNATURE,
    SITE_BARE,
    SITE_CALL,
    SITE_HERITAGE,
    SITE_NEW,
    SKIP,
    Frame,
    LaneWalk,
    Skip,
    squash,
)
from server.code.domain.extract.lane_units import (
    OwnedSite,
    SiteRule,
    ancestor_candidates,
    ancestor_dirs,
)
from server.code.domain.extract.lang_sql_model import Facet
from server.code.domain.extract.treesitter import ParsedFile, node_text

LANG_PHP = "php"

KIND_CLASS = "class"
KIND_INTERFACE = "interface"
KIND_TRAIT = "trait"
KIND_ENUM = "enum"

SITE_RULES: dict[str, SiteRule] = {
    # `$a->b()` and `A::b()` land on a method, never a free function. Neither the receiver's
    # class nor the class `A::b()` names is read, so a method the caller's class defines
    # under the same name is as likely a target as another class's
    SITE_CALL: SiteRule("calls", frozenset({KIND_FUNCTION}), caller_counts=True, members=True),
    # `b()` lands on a free function, never a method: PHP has no implicit `$this`. A free
    # function calling its own name recurses
    SITE_BARE: SiteRule("calls", frozenset({KIND_FUNCTION}), caller_counts=True, members=False),
    # `new Order()` lands on the class, not on its `__construct`
    SITE_NEW: SiteRule("calls", frozenset({KIND_CLASS})),
    SITE_HERITAGE: SiteRule("inherits", frozenset({KIND_CLASS, KIND_INTERFACE, KIND_TRAIT})),
}
# A script's statements outside every definition bind from the file's own unit
# (`lane_units.bind_lane_sites`)
TOP_LEVEL_UNIT = True

# how `lane_units.span_chunks` cuts a PHP file: one chunk per bodied function or method, and
# one per type that holds none (an interface, an enum of cases)
CHUNK_OPTIONS: dict[str, Any] = {
    "comment_leaders": ("//", "#", "/*", "*"),
    "comment_blocks": (("/*", "*/"),),
    "header_prefixes": ("<?php", "namespace ", "use ", "require", "include", "declare("),
    "unit_kinds": frozenset({KIND_FUNCTION}),
    "leaf_kinds": frozenset({KIND_CLASS, KIND_INTERFACE, KIND_TRAIT, KIND_ENUM}),
}

# Built-in functions and framework helpers a repository may shadow in a namespace: never a
# site as a bare call
_NOISE: frozenset[str] = frozenset(
    (
        "count strlen sprintf printf implode explode array_map array_filter array_keys "
        "array_values array_merge in_array is_array is_string is_null isset empty trim "
        "str_replace preg_match json_encode json_decode var_dump print_r dd dump config env "
        "app view response request route collect __ trans abort now"
    ).split()
)
# Query-builder and collection methods: a site only as a call on `$this`, `self`, `static`
# or `parent`
_RECEIVER_NOISE: frozenset[str] = frozenset(
    "get set has save delete find first all toArray".split()
)
# `new static`, `new self` and `new parent` name a class by where the call is, not by a name
# a site can bind
_OWN_CLASS = frozenset({"static", "self", "parent"})
# a path joined to one of these is relative to the file's own directory
_FILE_DIRS = frozenset({"__DIR__", "dirname(__FILE__)"})
# an include's left operand holds the includes nested in it (`require (require 'x') . 'a'`),
# so it is read for `_FILE_DIRS` only up to a width past `dirname( __FILE__ )`
# not a setting: it bounds what a crafted file costs
_MAX_FILE_DIR_BYTES = 64
# a parameter list holds the functions declared in its default values, and a union return
# type can run the file's length, so each is read from its first bytes only: `MAX_SIGNATURE`
# characters and the whitespace `squash` drops
# not a setting: it bounds what a crafted file costs, and changing it changes stored ids
_MAX_PARAMS_BYTES = 4 * MAX_SIGNATURE
# a group repeats its prefix in every name it holds, so a long prefix is copied once per name
# not a setting: it bounds what a crafted file costs, and changing it changes the stored rows
_MAX_USE_CHARS = 256
# a type's name enters the qualified name of every member it declares, and a function's the
# source id of every edge its body makes, so a type or a function named in this many bytes
# or more is not read: no symbol, and nothing inside it
# not a setting: it bounds what a crafted file costs
_MAX_NAME_BYTES = 256
# the paths one file's specifiers try in all, and the specifiers it holds: a real file's names
# each walk their whole ladder well within it, and a crafted group of names stops here
# not a setting: for the reason `_MAX_USE_CHARS` gives
_MAX_FILE_CANDIDATES = 50_000

_TYPE_KINDS: dict[str, str] = {
    "class_declaration": KIND_CLASS,
    "interface_declaration": KIND_INTERFACE,
    "trait_declaration": KIND_TRAIT,
    "enum_declaration": KIND_ENUM,
}
_FUNCTIONS = frozenset({"method_declaration", "function_definition"})
_RECEIVER_CALLS = frozenset({"member_call_expression", "nullsafe_member_call_expression"})
_INCLUDES = frozenset(
    {
        "require_expression",
        "require_once_expression",
        "include_expression",
        "include_once_expression",
    }
)


@functools.lru_cache(maxsize=1)
def _parser() -> Any:
    import tree_sitter
    import tree_sitter_php

    return tree_sitter.Parser(tree_sitter.Language(tree_sitter_php.language_php()))


def last_name(node: Any) -> Any:
    """The name a class or function reference ends in: `Order`, `App\\Models\\Order` and
    `\\strlen` → their last name; None for any other expression (a variable, `static`'s
    relative scope, an anonymous class)."""
    if node is None:
        return None
    if node.type == "name":
        return node
    if node.type == "qualified_name" and node.named_children:
        last = node.named_children[-1]
        return last if last.type == "name" else None
    return None


def literal(node: Any, source: bytes) -> str:
    """A quoted string's text when nothing is interpolated or escaped in it, else ''."""
    if node is None or node.type not in ("string", "encapsed_string"):
        return ""
    parts = node.named_children
    if not parts or any(p.type != "string_content" for p in parts):
        return ""
    return "".join(node_text(p, source) for p in parts)


def _overlong(name: Any) -> bool:
    """Whether a type's or a function's name is `_MAX_NAME_BYTES` bytes or more."""
    size: int = name.end_byte - name.start_byte
    return size >= _MAX_NAME_BYTES


class _PhpWalk(LaneWalk):
    """The PHP lane's walk: a type, a function or a method is a symbol; a call, an object
    creation, a base or interface clause entry and a trait `use` are sites; a `use`
    declaration and a `require` or `include` of a literal path are include specifiers. A
    type or a function named in `_MAX_NAME_BYTES` bytes or more is none of these, nor is
    anything inside it."""

    def __init__(self, pf: ParsedFile) -> None:
        super().__init__(pf)
        # the members and clauses of anonymous classes: no symbol and no inherits site, so
        # their calls are the enclosing definition's, as a closure's are
        self._unnamed: set[int] = set()
        self._specs: set[str] = set()  # what `includes` holds, each once
        # the namespace's `use … as` names → the last segment of the class or function each
        # imports: a class's and a function's alias of one name are two names in PHP
        self._class_aliases: dict[str, str] = {}
        self._function_aliases: dict[str, str] = {}

    def visit(self, node: Any, frame: Frame) -> Frame | Skip | None:
        t = node.type
        if t in _TYPE_KINDS:
            return self._type(node, frame, _TYPE_KINDS[t])
        if t in _FUNCTIONS:
            return self._function(node, frame)
        if t == "function_call_expression":
            name, text = self._named(node.child_by_field_name("function"), self._function_aliases)
            if text not in _NOISE:
                self.site(name, text, SITE_BARE, frame)
        elif t in _RECEIVER_CALLS:
            obj = node.child_by_field_name("object")
            own = obj is not None and obj.type == "variable_name" and self.text(obj) == "$this"
            self._call(node.child_by_field_name("name"), frame, own)
        elif t == "scoped_call_expression":
            scope = node.child_by_field_name("scope")
            own = scope is not None and scope.type == "relative_scope"
            self._call(node.child_by_field_name("name"), frame, own)
        elif t == "object_creation_expression":
            kids = node.named_children
            name, text = self._named(kids[0] if kids else None, self._class_aliases)
            if text.lower() not in _OWN_CLASS:
                self.site(name, text, SITE_NEW, frame)
        elif t in ("base_clause", "class_interface_clause", "use_declaration"):
            if node.id not in self._unnamed:
                for entry in node.named_children:  # a trait use's `{ … insteadof … }` is none
                    name, text = self._named(entry, self._class_aliases)
                    self.site(name, text, SITE_HERITAGE, frame)
            return SKIP
        elif t == "anonymous_class":
            body = node.child_by_field_name("body")
            members = body.named_children if body is not None else []
            self._unnamed.update(c.id for c in (*node.named_children, *members))
        elif t == "namespace_use_declaration":
            self._use(node)
            return SKIP
        elif t == "namespace_definition":  # each namespace declares its own aliases
            self._class_aliases.clear()
            self._function_aliases.clear()
        elif t in _INCLUDES:
            spec = self._include_spec(node.named_children[0] if node.named_children else None)
            if spec:
                self._include(spec)
        elif t in ("comment", "text"):
            return SKIP
        return None

    def _type(self, node: Any, frame: Frame, kind: str) -> Frame | Skip | None:
        name = node.child_by_field_name("name")
        if name is None:
            return None
        if _overlong(name):
            return SKIP
        type_name = self.text(name)
        # PHP declares a named type globally wherever it is written, a function's body or
        # an anonymous class's method included: no enclosing name enters its own
        top = Frame((), frame.owner, frame.locals)
        sig = f"{kind} {type_name}"
        return self.declare(node, type_name, kind, top, signature=sig, doc=self.doc_above())

    def _function(self, node: Any, frame: Frame) -> Frame | Skip | None:
        name = node.child_by_field_name("name")
        if name is None or node.id in self._unnamed:
            return None
        if _overlong(name):
            return SKIP
        if frame.owner >= 0 and self.in_body(frame):
            # a function declared in a function's body is a free function all the same
            frame = Frame((), frame.owner, frame.locals)
        params = node.child_by_field_name("parameters")
        returns = node.child_by_field_name("return_type")
        return self.declare(
            node,
            self.text(name),
            KIND_FUNCTION,
            frame,
            signature=self._bounded_text(params),
            has_body=node.child_by_field_name("body") is not None,
            return_type=self._bounded_text(returns),
            doc=self.doc_above(),
        )

    def _bounded_text(self, node: Any) -> str:
        """A parameter list's or a return type's text, whitespace collapsed and cut at
        `MAX_SIGNATURE` characters, read from its first `_MAX_PARAMS_BYTES` bytes; '' for no
        node."""
        if node is None:
            return ""
        end = min(node.end_byte, node.start_byte + _MAX_PARAMS_BYTES)
        text = self.source[node.start_byte : end].decode("utf-8", "replace")
        return squash(text)[:MAX_SIGNATURE]

    def _named(self, ref: Any, aliases: dict[str, str]) -> tuple[Any, str]:
        """The name node a class or function reference ends in, and the name it binds: an
        unqualified alias (`OrderModel` after `use App\\Models\\Order as OrderModel`) binds
        the name it imports, `Order`. Any other expression binds '', which `site` records as
        no site."""
        name = last_name(ref)
        if name is None:
            return ref, ""
        text = self.text(name)
        return name, aliases.get(text, text) if ref.type == "name" else text

    def _call(self, name: Any, frame: Frame, own: bool) -> None:
        """A method called on a receiver or a class (`$a->b()`, `A::b()`): a query-builder
        name is a site only on the caller's own object or class; `$a->$b()` is none."""
        if name is None or name.type != "name":
            return
        text = self.text(name)
        if own or text not in _RECEIVER_NOISE:
            self.site(name, text, SITE_CALL, frame)

    def _use(self, node: Any) -> None:
        """One specifier per imported name, fully qualified (`\\App\\Models\\Order`), which
        tells it from a `require` path, its namespace prefix joined in a group
        (`use App\\Models\\{Order, Line}`); a function or a constant's file is its
        namespace's, the name minus its last segment. A joined name of `_MAX_USE_CHARS` or
        more is dropped. A clause's alias (`as`) is held for the class or function it
        imports; a constant's is never a site's name."""
        group = node.child_by_field_name("body")
        prefix = ""
        if group is not None:
            ns = next((c for c in node.named_children if c.type == "namespace_name"), None)
            prefix = f"{self.text(ns)}\\" if ns is not None else ""
            clauses = group.named_children
        else:
            clauses = node.named_children
        whole = node.child_by_field_name("type")  # `use function …;` for every clause
        for clause in clauses:
            if clause.type != "namespace_use_clause" or not clause.named_children:
                continue
            name = self.text(clause.named_children[0])
            typed = whole if whole is not None else clause.child_by_field_name("type")
            alias = clause.child_by_field_name("alias")
            if alias is not None and (typed is None or typed.type == "function"):
                aliases = self._class_aliases if typed is None else self._function_aliases
                aliases[self.text(alias)] = name.rpartition("\\")[2]
            if len(prefix) + len(name) >= _MAX_USE_CHARS:
                continue
            fqn = "\\" + (prefix + name).lstrip("\\")
            if typed is not None:
                fqn = fqn.rpartition("\\")[0]
            if fqn:
                self._include(fqn)

    def _include(self, spec: str) -> None:
        """Hold an include specifier once: every name of `use function P\\{f, g}` is `P`. None
        past the `_MAX_FILE_CANDIDATES`th, as many as the paths `resolve_imports` tries in
        all: a crafted group stops there, and a real file holds far fewer."""
        if len(self._specs) < _MAX_FILE_CANDIDATES and spec not in self._specs:
            self._specs.add(spec)
            self.includes.append(spec)

    def _include_spec(self, arg: Any) -> str:
        """The path a `require` or `include` names: a literal as written, or a literal
        joined to `__DIR__` or `dirname(__FILE__)` as a path beside the file (`./…`); '' for
        anything else. A left operand longer than `_MAX_FILE_DIR_BYTES` names neither and is
        not read."""
        while arg is not None and arg.type == "parenthesized_expression":
            arg = arg.named_children[0] if arg.named_children else None
        if arg is None:
            return ""
        if arg.type != "binary_expression":
            path = literal(arg, self.source)
            # `\` starts a `use` name, and a path from a Windows drive's root names no
            # repository file
            return "" if path.startswith("\\") else path
        left = arg.child_by_field_name("left")
        if (
            left is None
            or left.end_byte - left.start_byte > _MAX_FILE_DIR_BYTES
            or "".join(self.text(left).split()) not in _FILE_DIRS
        ):
            return ""
        tail = literal(arg.child_by_field_name("right"), self.source)
        return f"./{tail.lstrip('/')}" if tail else ""


def parse_php(path: str, source: bytes) -> ParsedFile:
    """Every type, function and method of one PHP file, and the include specifiers it names.
    The tree stays on the result for the sites."""
    tree = bounded_parse.parse(_parser(), source)
    pf = ParsedFile(path=path, lang=LANG_PHP, tree=tree, source=source)
    walk = _PhpWalk(pf).run()
    pf.symbols, pf.includes = walk.symbols, walk.includes
    return pf


def reference_sites(pf: ParsedFile) -> list[OwnedSite]:
    """(line, name, kind, symbol) of every `call`, `bare`, `new` and `heritage` site, in
    source order, with the index in `pf.symbols` of the definition it is read in (-1 for a
    statement outside every definition): the parse's walk run again over its tree."""
    if pf.tree is None:
        return []
    return _PhpWalk(pf).run().sites


def facets(pf: ParsedFile) -> list[Facet]:
    """The file's facet rows: the Laravel and Symfony routes it registers or declares."""
    from server.code.domain.extract.php_routes import route_facets  # it reads this module

    return route_facets(pf)


def _candidates(from_path: str, spec: str) -> Iterator[str]:
    """The repository paths an include specifier may name, in the order they are tried.

    A path (`./x.php`, `lib/x.php`, `x.inc`, `helpers`) is joined to the file's directory
    when it starts with `./` or `../`, else tried under the file's directory, each ancestor
    and the root. A name (`\\App\\Models\\Order`; `_use` keeps each under
    `_MAX_USE_CHARS`) is PSR-4's file guessed without the autoload map:
    `App/Models/Order.php`, then with its first directory lower-cased
    (`app/Models/Order.php`), then the same with 1, 2 … leading segments dropped
    (`Models/Order.php`, `models/Order.php`, `Order.php`), each under the file's directory,
    each ancestor and the root. The most segments kept come first, then the
    nearest directory: the longer the path that matches, the more of the name it confirms."""
    if not spec.startswith("\\"):
        if spec.startswith(("./", "../")):
            rel = posixpath.normpath(posixpath.join(posixpath.dirname(from_path), spec))
            if not rel.startswith(".."):
                yield rel
        elif not spec.startswith("/"):
            yield from ancestor_candidates(from_path, spec)
        return
    parts = [p for p in spec.split("\\") if p]
    bases = (*ancestor_dirs(from_path), "")
    for k in range(len(parts)):
        first, *rest = parts[k:]
        # a directory's case varies (`App\` → `app/`), a class file's matches its class
        for head in dict.fromkeys((first, first.lower())) if rest else (first,):
            tail = "/".join((head, *rest)) + ".php"
            for base in bases:
                yield f"{base}/{tail}" if base else tail


def wanted_paths(from_path: str, specs: list[str]) -> list[str]:
    """Every repository path the specifiers may name, for one membership read: the first
    `_MAX_FILE_CANDIDATES` they try."""
    tried = chain.from_iterable(_candidates(from_path, spec) for spec in specs)
    return list(dict.fromkeys(islice(tried, _MAX_FILE_CANDIDATES)))


def resolve_imports(from_path: str, specs: list[str], present: set[str]) -> list[str]:
    """One indexed file per specifier: the first candidate `present` holds other than the
    file itself. A class from a package the namespace does not index resolves to nothing,
    unless a file at the end of its path (`Eloquent/Model.php` or `Model.php` for
    `Illuminate\\Database\\Eloquent\\Model`) is under the file's directory, an ancestor or
    the root. The specifiers try `_MAX_FILE_CANDIDATES` paths in all, in order; the ones
    left when they run out resolve to nothing."""
    out: dict[str, None] = {}
    left = _MAX_FILE_CANDIDATES
    for spec in specs:
        for path in _candidates(from_path, spec):
            if not left:
                return list(out)
            left -= 1
            if path in present and path != from_path:
                out[path] = None
                break
    return list(out)


__all__ = [
    "CHUNK_OPTIONS",
    "KIND_CLASS",
    "KIND_ENUM",
    "KIND_INTERFACE",
    "KIND_TRAIT",
    "LANG_PHP",
    "SITE_RULES",
    "TOP_LEVEL_UNIT",
    "facets",
    "last_name",
    "literal",
    "parse_php",
    "reference_sites",
    "resolve_imports",
    "wanted_paths",
]
