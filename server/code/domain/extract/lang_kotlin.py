"""Kotlin: classes, interfaces, objects, enum classes, type aliases, functions, bodied
properties, calls and the supertypes a class or an object lists.

Chunks and edges come from `lane_units`, not the stamped chunker and edge walker, so the
lane moves no stamp: a namespace gains its Kotlin rows by `loom code backfill --languages
kotlin --embed`. A package does not enter a qualified name, which the file's dotted scope
already keeps apart from another file's; an extension function is a member of its
receiver's name (`fun String.slug()` → `<scope>::String::slug`), a companion object's
members are its class's, and a secondary constructor is named after its class, as Java's
is (`<scope>::Item::Item`). An `import` names a class, which lives in a file named after it,
so each import is an include specifier that `resolve_imports` settles on a Kotlin, Java or
Scala file of the repository through the JVM import ladder (`jvm_imports`). Code outside
every definition (a Gradle script's DSL, a top-level property's initializer) is no caller,
so its calls are no sites.
"""

from __future__ import annotations

import functools
import re
from typing import Any

from server.code.domain.extract import bounded_parse, jvm_imports
from server.code.domain.extract.lane_tree import (
    KIND_FUNCTION,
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
from server.code.domain.extract.lane_units import OwnedSite, SiteRule
from server.code.domain.extract.treesitter import ParsedFile

LANG_KOTLIN = "kotlin"

KIND_CLASS = "class"  # a class of any modifier, and an object
KIND_INTERFACE = "interface"
KIND_ENUM = "enum"
KIND_TYPE = "type"  # a type alias

# The receiver's type is unknown, so a method the caller's class defines under the same
# name is as likely a target as another class's
SITE_RULES: dict[str, SiteRule] = {
    SITE_CALL: SiteRule("calls", frozenset({KIND_FUNCTION}), caller_counts=True),
    SITE_BARE: SiteRule("calls", frozenset({KIND_FUNCTION}), caller_counts=True),
    # an upper-case call constructs a class, or calls a function named like one
    # (`@Composable fun Greeting()`); a class wins over its own constructors, which Kotlin
    # and Java both name after it
    SITE_NEW: SiteRule(
        "calls", frozenset({KIND_CLASS, KIND_FUNCTION}), prefer_kinds=frozenset({KIND_CLASS})
    ),
    SITE_HERITAGE: SiteRule("inherits", frozenset({KIND_CLASS, KIND_INTERFACE})),
}

# how `lane_units.span_chunks` cuts a Kotlin file: one chunk per bodied function or
# property, and one per type that holds none (a data class, an interface, an enum)
CHUNK_OPTIONS: dict[str, Any] = {
    "comment_leaders": ("//", "/*", "*"),
    "comment_blocks": (("/*", "*/"),),
    "header_prefixes": ("package ", "import ", "@file:"),
    "unit_kinds": frozenset({KIND_FUNCTION}),
    "leaf_kinds": frozenset({KIND_CLASS, KIND_INTERFACE, KIND_ENUM, KIND_TYPE}),
}

# Scope functions and functions of the standard library and coroutines that never name
# repository code: a site only as a call on `this` or `super`, never as a bare word
_NOISE: frozenset[str] = frozenset(
    (
        "let also apply run with takeIf map filter forEach flatMap first firstOrNull toList "
        "toMutableList toString equals hashCode println print listOf mutableListOf mapOf "
        "mutableMapOf setOf emptyList require requireNotNull check error TODO lazy launch "
        "async runBlocking withContext copy"
    ).split()
)
_OWN_RECEIVERS = frozenset({"this_expression", "super_expression"})

# the class modifiers a type's signature keeps: they say what kind of class it is
_CLASS_WORDS = frozenset({"enum", "data", "sealed", "annotation", "value"})
_TYPE_KEYWORDS = frozenset({"fun", "class", "interface"})
_COMMENTS = frozenset({"line_comment", "block_comment"})
# the declarations of a parameter or a local, whose first child names it
_LOCALS = frozenset({"parameter", "variable_declaration", "catch_block"})
# A blank between code and a closing brace on one line: a `;` in its place ends the member
# before it as a line break does, and keeps every byte at its offset; the indentation of a
# brace on its own line and an empty `{ }` stay as written
_BLANK_BEFORE_BRACE = re.compile(rb"(?<=[^\s{])[ \t]\}")


@functools.lru_cache(maxsize=1)
def _parser() -> Any:
    import tree_sitter
    import tree_sitter_kotlin

    return tree_sitter.Parser(tree_sitter.Language(tree_sitter_kotlin.language()))


def _drops_tail(tree: Any, source: bytes) -> bool:
    """Whether the tree ends in an ERROR that runs to the end of the file past every node
    it holds: tree-sitter-kotlin's recovery after some one-line class bodies
    (`class A { companion object { fun of() = A() } }`) leaves the lines after it unread."""
    kids = tree.root_node.children
    if not kids or kids[-1].type != "ERROR":
        return False
    error = kids[-1]
    read_to = error.children[-1].end_byte if error.children else error.start_byte
    return bool(source[read_to : error.end_byte].strip())


def _parse_tree(source: bytes) -> Any:
    """The file's tree; when the grammar leaves its tail unread, the tree of the same bytes
    with a `;` in place of each blank between code and a `}`, if that one parses and reads
    to the end."""
    tree = bounded_parse.parse(_parser(), source)
    if not _drops_tail(tree, source):
        return tree
    try:
        ended = bounded_parse.parse(_parser(), _BLANK_BEFORE_BRACE.sub(b";}", source))
    except bounded_parse.ParseTimeout:
        return tree  # the second parse failed: keep what the first one read
    return tree if _drops_tail(ended, source) else ended


def _type_name(node: Any) -> Any:
    """The identifier a type ends in: `Item`, `List<T>` → `List`, `com.acme.Item` → `Item`,
    `Item?` → `Item`; None for a function type."""
    if node is not None and node.type == "nullable_type":
        node = node.named_children[0] if node.named_children else None
    if node is None or node.type != "user_type":
        return None
    return next((c for c in reversed(node.named_children) if c.type == "identifier"), None)


def _supertype(spec: Any) -> Any:
    """The identifier a `delegation_specifier` names: the superclass of `Base()`, the
    interface of `Iface` and of `Iface by impl`."""
    node = spec.named_children[0] if spec.named_children else None
    if node is not None and node.type in ("constructor_invocation", "explicit_delegation"):
        node = node.named_children[0] if node.named_children else None
    return _type_name(node)


def _parts(node: Any) -> tuple[Any, Any, Any]:
    """(receiver type, value parameters, declared type) of a function or a property: the
    receiver is the type before the `.` ahead of the name, the declared type the one after
    the `:` that follows the parameters (a property's name and type sit in its
    `variable_declaration`)."""
    receiver = params = returns = last = None
    colon = False
    for c in node.children:
        t = c.type
        if not c.is_named:
            if t == "." and params is None:
                receiver = last
            elif t == ":" and params is not None:
                colon = True
            continue
        if t == "function_value_parameters":
            params = c
        elif t == "variable_declaration":
            params = c
            returns = next((n for n in c.named_children[1:] if n.type != "identifier"), None)
        elif colon and returns is None:
            returns = c
        last = c
    return receiver, params, returns


class _KtWalk(LaneWalk):
    """The Kotlin lane's walk: a type, an object, a function, a secondary constructor or a
    property with an accessor body is a symbol; a call and a supertype are sites; an
    import is an include specifier."""

    COMMENT_TYPES = _COMMENTS

    def __init__(self, pf: ParsedFile) -> None:
        super().__init__(pf)
        self.package = ""

    def visit(self, node: Any, frame: Frame) -> Frame | Skip | None:
        t = node.type
        if t == "call_expression":
            self._call(node, frame)
        elif t in _LOCALS:
            local = node.named_children[0] if node.named_children else None
            # a top-level property is a member of the package, not a local of the functions
            # declared after it
            if (
                local is not None
                and local.type == "identifier"
                and frame.owner >= 0
                and self.symbols[frame.owner].kind == KIND_FUNCTION
            ):
                frame.locals.add(self.text(local))
        elif t == "function_declaration":
            return self._function(node, frame)
        elif t == "property_declaration":
            return self._property(node, frame)
        elif t == "class_declaration":
            return self._class(node, frame)
        elif t == "object_declaration":
            name = node.child_by_field_name("name")
            if name is not None:
                return self._type(node, name, KIND_CLASS, f"object {self.text(name)}", frame)
        elif t == "secondary_constructor":
            # named after its class, as Java names a constructor; an ERROR tree may hold one
            # outside every class
            params = next(
                (c for c in node.named_children if c.type == "function_value_parameters"), None
            )
            return self.declare(
                node,
                frame.names[-1] if frame.names else "constructor",
                KIND_FUNCTION,
                frame,
                signature=squash(self.text(params)) if params is not None else "",
                has_body=any(c.type == "block" for c in node.named_children),
                doc=self.doc_above(),
            )
        elif t == "type_alias":
            name = node.child_by_field_name("type")
            if name is not None:
                alias = self.text(name)
                self.declare(
                    node,
                    alias,
                    KIND_TYPE,
                    frame,
                    signature=f"typealias {alias}",
                    doc=self.doc_above(),
                )
            return SKIP
        elif t == "import":
            self._import(node)
            return SKIP
        elif t == "package_header":
            self.package = self._dotted(node)
            return SKIP
        elif t in _COMMENTS or t == "file_annotation":
            return SKIP
        return None

    def site(self, node: Any, name: str, kind: str, frame: Frame) -> None:
        """A site read in a definition; code outside every definition calls from no unit."""
        if frame.owner >= 0:
            super().site(node, name, kind, frame)

    def _dotted(self, node: Any) -> str:
        """The dotted name of a package header or an import, backticks dropped."""
        q = next((c for c in node.named_children if c.type == "qualified_identifier"), None)
        parts = q.named_children if q is not None else node.named_children[:1]
        return ".".join(self.text(p).strip("`") for p in parts if p.type == "identifier")

    def _import(self, node: Any) -> None:
        """An import of a class the repository may hold; a `*` import names a package, and
        the platforms' packages name no repository file."""
        if any(c.type == "*" for c in node.children):
            return
        dotted = self._dotted(node)
        if dotted and not jvm_imports.is_platform(dotted):
            self.includes.extend(jvm_imports.import_specs(self.pf.path, self.package, dotted))

    def _class(self, node: Any, frame: Frame) -> Frame | None:
        name = node.child_by_field_name("name")
        if name is None:
            return None
        words: list[str] = []
        for c in node.children:
            if c.type == "modifiers":
                words.extend(
                    w
                    for m in c.named_children
                    if m.type == "class_modifier" and (w := self.text(m)) in _CLASS_WORDS
                )
            elif not c.is_named and c.type in _TYPE_KEYWORDS:
                words.append(c.type)
        kind = (
            KIND_INTERFACE if "interface" in words else KIND_ENUM if "enum" in words else KIND_CLASS
        )
        return self._type(node, name, kind, f"{' '.join(words)} {self.text(name)}", frame)

    def _type(self, node: Any, name: Any, kind: str, signature: str, frame: Frame) -> Frame:
        """Declare a class or an object, and a `heritage` site for each supertype it lists."""
        inner = self.declare(
            node, self.text(name), kind, frame, signature=signature, doc=self.doc_above()
        )
        for c in node.named_children:
            if c.type == "delegation_specifiers":
                for spec in c.named_children:
                    target = _supertype(spec)
                    if target is not None:
                        self.site(target, self.text(target), SITE_HERITAGE, inner)
        return inner

    def _member_frame(self, receiver: Any, frame: Frame) -> Frame:
        """The frame an extension declares in: its receiver's name joins the enclosing ones."""
        name = _type_name(receiver)
        if name is None:
            return frame
        return Frame((*frame.names, self.text(name)), frame.owner, frame.locals)

    def _function(self, node: Any, frame: Frame) -> Frame | None:
        name = node.child_by_field_name("name")
        if name is None:
            return None
        receiver, params, returns = _parts(node)
        type_params = next((c for c in node.named_children if c.type == "type_parameters"), None)
        sig = "".join(self.text(p) for p in (type_params, params) if p is not None)
        return self.declare(
            node,
            self.text(name),
            KIND_FUNCTION,
            self._member_frame(receiver, frame),
            signature=squash(sig),
            has_body=any(c.type == "function_body" for c in node.named_children),
            return_type=squash(self.text(returns)) if returns is not None else "",
            doc=self.doc_above(),
        )

    def _property(self, node: Any, frame: Frame) -> Frame | None:
        """A property whose getter or setter has a body is a function; any other is none,
        and its initializer reads in the definition around it."""
        if not any(
            c.type in ("getter", "setter")
            and any(b.type == "function_body" for b in c.named_children)
            for c in node.named_children
        ):
            return None
        receiver, var, returns = _parts(node)
        ident = var.named_children[0] if var is not None and var.named_children else None
        if ident is None or ident.type != "identifier":
            return None
        return self.declare(
            node,
            self.text(ident),
            KIND_FUNCTION,
            self._member_frame(receiver, frame),
            signature="property",
            return_type=squash(self.text(returns)) if returns is not None else "",
            doc=self.doc_above(),
        )

    def _call(self, node: Any, frame: Frame) -> None:
        """The site a call names: a bare word, or a member on a receiver (`a.b()`, `a?.b()`);
        an upper-case name constructs a class. A library name is a site only on `this` or
        `super`."""
        callee = node.named_children[0] if node.named_children else None
        if callee is None:
            return
        own = False
        if callee.type == "identifier":
            name, kind = callee, SITE_BARE
        elif callee.type == "navigation_expression" and callee.named_children:
            parts = callee.named_children
            name, kind = parts[-1], SITE_CALL
            own = parts[0].type in _OWN_RECEIVERS
        else:
            return  # a call of a call's result, a lambda or an index
        if name.type != "identifier":
            return
        text = self.text(name)
        if text in _NOISE and not own:
            return
        self.site(name, text, SITE_NEW if text[:1].isupper() else kind, frame)


def parse_kotlin(path: str, source: bytes) -> ParsedFile:
    """Every type, function and bodied property of one Kotlin file, and its imports as
    include specifiers. The tree stays on the result for the sites; its node offsets index
    the file's own bytes, also after the re-parse, which keeps every offset; read node text
    with `node_text(node, pf.source)`, not `Node.text`."""
    pf = ParsedFile(path=path, lang=LANG_KOTLIN, tree=_parse_tree(source), source=source)
    walk = _KtWalk(pf).run()
    pf.symbols, pf.includes = walk.symbols, walk.includes
    return pf


def reference_sites(pf: ParsedFile) -> list[OwnedSite]:
    """(line, name, kind, symbol) of every `call`, `bare`, `new` and `heritage` site, in
    source order, with the index in `pf.symbols` of the definition it is read in: the
    parse's walk run again over its tree."""
    if pf.tree is None:
        return []
    return _KtWalk(pf).run().sites


def wanted_paths(from_path: str, specs: list[str]) -> list[str]:
    """Every repository path the imports may name, for one membership read."""
    return jvm_imports.wanted_paths(from_path, specs, LANG_KOTLIN)


def resolve_imports(from_path: str, specs: list[str], present: set[str]) -> list[str]:
    """The indexed files the imports name (`jvm_imports.resolve_imports`): per specifier,
    the first candidate `present` holds; a class of a library resolves to nothing."""
    return jvm_imports.resolve_imports(from_path, specs, present, LANG_KOTLIN)


__all__ = [
    "CHUNK_OPTIONS",
    "KIND_CLASS",
    "KIND_ENUM",
    "KIND_INTERFACE",
    "KIND_TYPE",
    "LANG_KOTLIN",
    "SITE_RULES",
    "parse_kotlin",
    "reference_sites",
    "resolve_imports",
    "wanted_paths",
]
