"""C#: classes, structs, interfaces, enums, records, delegates, their members, calls,
`new` and base lists.

Chunks and edges come from `lane_units`, not the stamped chunker and edge walker, so the
lane moves no stamp: a namespace gains its C# rows by `loom code backfill --languages
csharp --embed`. A `using` names a namespace, not a file, so the lane records no include
edges; a namespace does not enter a qualified name, which the file's dotted scope already
keeps apart from another file's. The ASP.NET Core routes a file declares or maps are its
facet rows (`cs_routes`).
"""

from __future__ import annotations

import functools
from typing import Any

from server.code.domain.extract import bounded_parse
from server.code.domain.extract.cs_routes import route_facets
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
from server.code.domain.extract.lang_sql_model import Facet
from server.code.domain.extract.treesitter import ParsedFile

LANG_CSHARP = "csharp"

KIND_CLASS = "class"
KIND_STRUCT = "struct"
KIND_INTERFACE = "interface"
KIND_ENUM = "enum"
KIND_TYPE = "type"  # a delegate

# The receiver's type is unknown, so a method the caller's class defines under the same
# name is as likely a target as another class's
SITE_RULES: dict[str, SiteRule] = {
    SITE_CALL: SiteRule("calls", frozenset({KIND_FUNCTION}), caller_counts=True),
    SITE_BARE: SiteRule("calls", frozenset({KIND_FUNCTION}), caller_counts=True),
    # `new Invoice()` lands on the type, not on its constructor
    SITE_NEW: SiteRule("calls", frozenset({KIND_CLASS, KIND_STRUCT})),
    SITE_HERITAGE: SiteRule("inherits", frozenset({KIND_CLASS, KIND_INTERFACE})),
}
# Top-level statements bind from the file's own unit (`lane_units.bind_lane_sites`)
TOP_LEVEL_UNIT = True

# how `lane_units.span_chunks` cuts a C# file: one chunk per bodied member, and one per type
# that holds none (an enum, a record, an interface)
CHUNK_OPTIONS: dict[str, Any] = {
    "comment_leaders": ("//", "/*", "*"),
    "comment_blocks": (("/*", "*/"),),
    "header_prefixes": ("using ", "global using ", "namespace ", "[assembly:"),
    "unit_kinds": frozenset({KIND_FUNCTION}),
    "leaf_kinds": frozenset({KIND_CLASS, KIND_STRUCT, KIND_INTERFACE, KIND_ENUM, KIND_TYPE}),
}

# Methods of the base class library and LINQ that never name repository code: a site only
# as a call on `this` or `base`, never as a bare word
_NOISE: frozenset[str] = frozenset(
    (
        "ToString Equals GetHashCode GetType Add Remove Contains Clear Any All Where Select "
        "SelectMany First FirstOrDefault Single SingleOrDefault ToList ToArray ToDictionary "
        "Count Sum Max Min OrderBy OrderByDescending GroupBy Dispose DisposeAsync "
        "ConfigureAwait Invoke Format Join Concat Append Split Trim Replace StartsWith "
        "EndsWith TryGetValue GetValueOrDefault Wait Result nameof"
    ).split()
)
_OWN_RECEIVERS = frozenset({"this", "base"})

_TYPE_KINDS: dict[str, str] = {
    "class_declaration": KIND_CLASS,
    "struct_declaration": KIND_STRUCT,
    "interface_declaration": KIND_INTERFACE,
    "enum_declaration": KIND_ENUM,
    "record_declaration": KIND_CLASS,  # `record struct` is a struct
}
_TYPE_WORDS = frozenset({"class", "struct", "interface", "enum", "record"})
# the function declarations, by the field that holds their declared return type ('' for none)
_FUNCTIONS: dict[str, str] = {
    "method_declaration": "returns",
    "local_function_statement": "type",
    "operator_declaration": "type",
    "conversion_operator_declaration": "type",
    "constructor_declaration": "",
    "destructor_declaration": "",
}
_PROPERTIES = frozenset({"property_declaration", "indexer_declaration", "event_declaration"})
# the declarations of a parameter or local, and the field that names it
_LOCALS: dict[str, str] = {
    "parameter": "name",
    "variable_declarator": "name",
    "foreach_statement": "left",
}


@functools.lru_cache(maxsize=1)
def _parser() -> Any:
    import tree_sitter
    import tree_sitter_c_sharp

    return tree_sitter.Parser(tree_sitter.Language(tree_sitter_c_sharp.language()))


def _last_name(node: Any) -> Any:
    """The identifier a type or member name ends in: `Invoice`, `List<T>` → `List`,
    `Acme.Billing.Invoice` and `global::Acme.Invoice` → `Invoice`; None for any other
    expression (a predefined type, an array)."""
    while node is not None:
        t = node.type
        if t == "identifier":
            return node
        if t == "generic_name":
            node = node.named_children[0] if node.named_children else None
        elif t in ("qualified_name", "alias_qualified_name", "member_binding_expression"):
            node = node.child_by_field_name("name")
        elif t == "primary_constructor_base_type":
            node = node.child_by_field_name("type")
        else:
            return None
    return None


class _CsWalk(LaneWalk):
    """The C# lane's walk: a type, a bodied member or a local function is a symbol; an
    invocation, an object creation and a base list entry are sites."""

    def visit(self, node: Any, frame: Frame) -> Frame | Skip | None:
        t = node.type
        if t in _TYPE_KINDS:
            return self._type(node, frame, _TYPE_KINDS[t])
        if t in _FUNCTIONS:
            return self._function(node, frame, t)
        if t in _PROPERTIES:
            return self._property(node, frame, t)
        if t == "delegate_declaration":
            return self._delegate(node, frame)
        if t == "invocation_expression":
            self._call(node.child_by_field_name("function"), frame)
        elif t == "object_creation_expression":
            name = _last_name(node.child_by_field_name("type"))
            if name is not None:
                self.site(name, self.text(name), SITE_NEW, frame)
        elif t == "base_list":
            for entry in node.named_children:
                name = _last_name(entry)
                if name is not None:
                    self.site(name, self.text(name), SITE_HERITAGE, frame)
        elif t in _LOCALS:
            local = node.child_by_field_name(_LOCALS[t])
            if local is not None and local.type == "identifier" and self.in_body(frame):
                frame.locals.add(self.text(local))
        elif t in ("using_directive", "comment"):
            return SKIP
        return None

    def _type(self, node: Any, frame: Frame, kind: str) -> Frame | None:
        name = node.child_by_field_name("name")
        if name is None:
            return None
        words = [c.type for c in node.children if not c.is_named and c.type in _TYPE_WORDS]
        if kind == KIND_CLASS and "struct" in words:
            kind = KIND_STRUCT
        type_name = self.text(name)
        # `Result` and `Result<T>` are two types
        sig = f"{' '.join(words)} {type_name}{self._part(node, 'type_parameter_list')}"
        return self.declare(node, type_name, kind, frame, signature=sig, doc=self.doc_above())

    def _delegate(self, node: Any, frame: Frame) -> Skip:
        """A delegate is a `type`. The walk does not descend: its parameters are not locals
        of the code around it."""
        name = node.child_by_field_name("name")
        if name is not None:
            type_name = self.text(name)
            sig = f"delegate {type_name}{self._part(node, 'type_parameter_list')}"
            self.declare(node, type_name, KIND_TYPE, frame, signature=sig, doc=self.doc_above())
        return SKIP

    def _function(self, node: Any, frame: Frame, t: str) -> Frame | None:
        if t == "operator_declaration":
            op = node.child_by_field_name("operator")
            name = f"operator{self.text(op)}" if op is not None else ""
        elif t == "conversion_operator_declaration":
            target = node.child_by_field_name("type")
            name = f"operator {squash(self.text(target))}" if target is not None else ""
        else:
            ident = node.child_by_field_name("name")
            name = self.text(ident) if ident is not None else ""
            if name and t == "destructor_declaration":
                name = f"~{name}"
        if not name:
            return None
        # `Run(int x)` and `Run<T>(int x)` are two methods
        sig = self._part(node, "type_parameter_list") + self._part(node, "parameter_list")
        # an explicit interface implementation (`IEnumerable.()`) and a static constructor
        # (`static ()`) each keep apart from the member of the same parameters beside them
        if t == "constructor_declaration" and any(
            c.type == "modifier" and self.text(c) == "static" for c in node.named_children
        ):
            sig = f"static {sig}"
        sig = self._part(node, "explicit_interface_specifier") + sig
        returns = node.child_by_field_name(_FUNCTIONS[t]) if _FUNCTIONS[t] else None
        return self.declare(
            node,
            name,
            KIND_FUNCTION,
            frame,
            signature=sig,
            has_body=node.child_by_field_name("body") is not None,
            return_type=squash(self.text(returns)) if returns is not None else "",
            doc=self.doc_above(),
        )

    def _property(self, node: Any, frame: Frame, t: str) -> Frame | None:
        """A property, indexer or event with an accessor body or an `=>` value is a function;
        an auto-property is none, and its initializer reads in the type. An explicit interface
        specifier prefixes the signature, as a method's does."""
        value = node.child_by_field_name("value")
        accessors = node.child_by_field_name("accessors")
        bodied = (value is not None and value.type == "arrow_expression_clause") or (
            accessors is not None
            and any(a.child_by_field_name("body") is not None for a in accessors.named_children)
        )
        if not bodied:
            return None
        if t == "indexer_declaration":
            # indexers overload by their parameters, as methods do
            params = node.child_by_field_name("parameters")
            name, sig = "this", squash(self.text(params)) if params is not None else ""
        else:
            ident = node.child_by_field_name("name")
            if ident is None:
                return None
            name, sig = self.text(ident), "property"
        type_node = node.child_by_field_name("type")
        return self.declare(
            node,
            name,
            KIND_FUNCTION,
            frame,
            signature=self._part(node, "explicit_interface_specifier") + sig,
            return_type=squash(self.text(type_node)) if type_node is not None else "",
            doc=self.doc_above(),
        )

    def _part(self, node: Any, child_type: str) -> str:
        """The squashed text of `node`'s named child of `child_type`, '' when it has none."""
        part = next((c for c in node.named_children if c.type == child_type), None)
        return squash(self.text(part)) if part is not None else ""

    def _call(self, fn: Any, frame: Frame) -> None:
        """The site an invocation's function names: a bare word or a generic name, or a
        member on a receiver (`a.B()`, `a?.B()`); a library name is a site only on `this`
        or `base`."""
        if fn is None:
            return
        t = fn.type
        if t in ("identifier", "generic_name"):
            name = _last_name(fn)
            kind, own = SITE_BARE, False
        elif t == "member_access_expression":
            name = _last_name(fn.child_by_field_name("name"))
            receiver = fn.child_by_field_name("expression")
            kind, own = SITE_CALL, receiver is not None and receiver.type in _OWN_RECEIVERS
        elif t == "conditional_access_expression":
            binding = next(
                (c for c in fn.named_children if c.type == "member_binding_expression"), None
            )
            name = _last_name(binding)
            kind, own = SITE_CALL, False
        else:
            return
        if name is None:
            return
        text = self.text(name)
        if text not in _NOISE or own:
            self.site(name, text, kind, frame)


def parse_csharp(path: str, source: bytes) -> ParsedFile:
    """Every type, bodied member and local function of one C# file. The tree stays on the
    result for the sites."""
    tree = bounded_parse.parse(_parser(), source)
    pf = ParsedFile(path=path, lang=LANG_CSHARP, tree=tree, source=source)
    pf.symbols = _CsWalk(pf).run().symbols
    return pf


def reference_sites(pf: ParsedFile) -> list[OwnedSite]:
    """(line, name, kind, symbol) of every `call`, `bare`, `new` and `heritage` site, in
    source order, with the index in `pf.symbols` of the definition it is read in (-1 for a
    top-level statement): the parse's walk run again over its tree."""
    if pf.tree is None:
        return []
    return _CsWalk(pf).run().sites


def facets(pf: ParsedFile) -> list[Facet]:
    """The file's facet rows: the ASP.NET Core routes it declares or maps."""
    return route_facets(pf)


__all__ = [
    "CHUNK_OPTIONS",
    "KIND_CLASS",
    "KIND_ENUM",
    "KIND_INTERFACE",
    "KIND_STRUCT",
    "KIND_TYPE",
    "LANG_CSHARP",
    "SITE_RULES",
    "TOP_LEVEL_UNIT",
    "facets",
    "parse_csharp",
    "reference_sites",
]
