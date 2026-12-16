"""TypeScript's and JavaScript's rules for a rename plan's facts: the role each identifier
token plays, the scope a lookup from it starts in, and how a name resolves (lexical
scopes, `var` hoisted to its function, a type and a value of one name kept apart). Pure:
tree-sitter nodes arrive as arguments, and `facts.file_facts` drives these functions over
one file of the `typescript`, `tsx` or `javascript` grammar.

Every node type and field name the rules read is in `NODE_TYPES`, `TOKENS` and `FIELDS`,
which `tests/unit/test_code_rename_grammar_probe.py` checks against the loaded grammars
(the types of `TS_ONLY` against TypeScript's alone): a grammar upgrade that renames a node
fails that test instead of dropping sites.

Two namespaces: a TypeScript interface or type alias binds a type, a `let`, `const`,
`var`, function, parameter or `catch` a value, and a class, an enum, a namespace or an
import both (`space`). A read of a type (`type_ref`) finds the bindings of types, any
other read those of values. A member of a class, an interface or an object literal
binds in that body's scope under a space no read finds: only a receiver reaches it. An
enum's member is read by its name inside the enum's body too (`All = Read | Write`), so
it binds there as a type and a value. A JavaScript `export * from` re-exports its
module's names and binds none in the file (`facts.star_binds`). CommonJS (`require`,
`module.exports`, `exports.X`) and a dynamic `import()`, with the parameters of its
`.then` callback, are `commonjs` sites, which the plan leaves to the agent. A JSX tag
that starts with a lowercase letter (`<title>`), and a namespaced JSX name, is a
`string`: JSX passes it to `createElement` as one, and reads no variable; a hyphenated
tag (`<my-el>`) is one token, so a name inside it is text. Any other tag is a `ref`
flagged `Occ.tag`, which a lowercase new name would turn into a string. An ambient
module or an augmentation (`declare module "./m" {}`, `declare global {}`) merges its
declarations into bindings outside the file, so its file is read as one a `with` makes
dynamic.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from server.code.domain.extract.treesitter import node_text
from server.code.domain.rename.facts import (
    Binding,
    Role,
    Scope,
    ScopeInfo,
    ScopeKind,
    TextMatch,
    VarKind,
    intrinsic,
)

IDENT_TYPES = frozenset(
    {
        "identifier",
        "property_identifier",
        "type_identifier",
        "shorthand_property_identifier",
        "shorthand_property_identifier_pattern",
        "statement_identifier",
    }
)
# A read no binding reaches is a global: no partial binding makes another answer (`Occ.also`).
BUILTINS: frozenset[str] = frozenset()
# Function-like scope nodes: a declaration's name binds around it, an expression's inside it.
_FUNCTION_DECLS = frozenset(
    {"function_declaration", "generator_function_declaration", "function_signature"}
)
_FUNCTION_EXPRS = frozenset({"function_expression", "generator_function"})
_SIGNATURES = frozenset(
    {
        "method_signature",
        "abstract_method_signature",
        "call_signature",
        "construct_signature",
        "function_type",
        "constructor_type",
    }
)
# A class field's initializer runs as a method does, with `this` the instance.
_CLASS_FIELDS = frozenset({"field_definition", "public_field_definition"})
_FUNCTIONS = _FUNCTION_DECLS | _FUNCTION_EXPRS | _SIGNATURES | _CLASS_FIELDS
_FUNCTIONS |= {"arrow_function", "method_definition", "class_static_block"}
_CLASS_DECLS = frozenset({"class_declaration", "abstract_class_declaration"})
_CLASSES = _CLASS_DECLS | {"class", "interface_declaration", "enum_declaration"}
# Classes and interfaces whose type parameters open an annotation scope around their
# body and bases, which a method nested in the body sees.
_GENERIC = _CLASS_DECLS | {"class", "interface_declaration"}
_HERITAGE = frozenset({"class_heritage", "extends_type_clause"})
_OBJECTS = frozenset({"object", "object_type"})
_NAMESPACES = frozenset({"internal_module", "module"})
# Block scopes: a `let`, `const`, class or function declaration binds in the nearest one,
# a `var` passes them to its function. A function's, a `catch` clause's or a namespace's
# body block is its node's own scope.
_BLOCKS = frozenset(
    {"statement_block", "for_statement", "for_in_statement", "switch_body", "catch_clause"}
)
_MERGED_BODIES = _FUNCTIONS | _NAMESPACES | {"catch_clause"}
# Patterns a declaration or an assignment binds names through.
_PATTERNS = frozenset(
    {
        "object_pattern",
        "array_pattern",
        "rest_pattern",
        "pair_pattern",
        "assignment_pattern",
        "object_assignment_pattern",
    }
)
_PARAMETERS = frozenset({"required_parameter", "optional_parameter"})
# The declaration whose `name` a token is, and the kind of variable it binds.
_DECL_NAMES: dict[str, VarKind] = {
    "function_declaration": "def",
    "generator_function_declaration": "def",
    "function_signature": "def",
    "function_expression": "def",
    "generator_function": "def",
    "class_declaration": "class",
    "abstract_class_declaration": "class",
    "class": "class",
    "interface_declaration": "interface",
    "type_alias_declaration": "type",
    "enum_declaration": "enum",
    "internal_module": "namespace",
    "module": "namespace",
    "type_parameter": "type",
}
# The members a body declares, by the field of their name.
_MEMBER_NAMES = {
    "method_definition": "name",
    "public_field_definition": "name",
    "field_definition": "property",
    "property_signature": "name",
    "method_signature": "name",
    "abstract_method_signature": "name",
}
# The child a receiver's root name is read from, by the receiver's node type.
_RECEIVER_PARTS = {
    "member_expression": "object",
    "subscript_expression": "object",
    "call_expression": "function",
    "new_expression": "constructor",
}
_WRAPPERS = frozenset(
    {
        "parenthesized_expression",
        "await_expression",
        "non_null_expression",
        "as_expression",
        "satisfies_expression",
    }
)
_STRINGS = frozenset({"string", "template_string"})
_STRING_PARTS = _STRINGS | {"string_fragment", "escape_sequence"}
_TEXT_TYPES: dict[str, Role] = {
    "comment": "comment",
    "html_comment": "comment",
    "jsx_text": "jsx_text",
}
# A JSX element's tags, whose `name` reads a variable unless it is `intrinsic`, and a
# namespaced tag or attribute name (`<svg:rect>`, `xlink:href`): the node types the
# `typescript` grammar lacks and the `tsx` one has.
ELEMENT_TAGS = frozenset({"jsx_opening_element", "jsx_closing_element", "jsx_self_closing_element"})
JSX_ONLY = ELEMENT_TAGS | {"jsx_namespace_name"}
_OTHER_TYPES = frozenset(
    "program type_parameters import_statement import_specifier import_clause"
    " namespace_import named_imports import_require_clause export_statement"
    " export_specifier export_clause namespace_export nested_identifier"
    " nested_type_identifier generic_type type_annotation variable_declarator"
    " lexical_declaration variable_declaration formal_parameters arrow_function"
    " assignment_expression pair enum_body enum_assignment private_property_identifier"
    " binary_expression call_expression new_expression member_expression import arguments"
    " this super with_statement union_type literal_type null undefined type_arguments"
    " ambient_declaration".split()
)
NODE_TYPES = IDENT_TYPES.union(
    _FUNCTIONS,
    _CLASSES,
    _HERITAGE,
    _OBJECTS,
    _NAMESPACES,
    _BLOCKS,
    _PATTERNS,
    _PARAMETERS,
    _DECL_NAMES,
    _MEMBER_NAMES,
    _RECEIVER_PARTS,
    _WRAPPERS,
    _STRING_PARTS,
    _TEXT_TYPES,
    JSX_ONLY,
    _OTHER_TYPES,
)
# The anonymous tokens the rules read by type, which is a keyword's own text.
TOKENS = frozenset({"default"})
# The node types and fields the JavaScript grammar lacks: TypeScript's types, signatures
# and declarations; and the node types TypeScript's grammars lack: JavaScript's spelling
# of a class field.
TS_ONLY = frozenset(
    "type_identifier type_annotation type_parameters type_parameter generic_type"
    " nested_type_identifier nested_identifier union_type literal_type object_type"
    " function_type constructor_type call_signature construct_signature"
    " function_signature method_signature abstract_method_signature property_signature"
    " public_field_definition abstract_class_declaration interface_declaration"
    " extends_type_clause type_alias_declaration enum_declaration enum_body"
    " enum_assignment internal_module module required_parameter optional_parameter"
    " import_require_clause non_null_expression as_expression satisfies_expression"
    " type_arguments ambient_declaration".split()
)
TS_ONLY_FIELDS = frozenset({"module", "type", "type_parameters"})
JS_ONLY = frozenset({"field_definition"})
FIELDS = frozenset(
    "name body value alias source parameter parameters pattern type_parameters left"
    " right kind function object property constructor index operator module"
    " arguments key label type".split()
).union(_RECEIVER_PARTS.values(), _MEMBER_NAMES.values())
# Calls that load a module at run time: what they bind is CommonJS, or a dynamic import.
_LOADERS = frozenset({"require", "import"})
# Objects whose members are a CommonJS module's exports.
_EXPORTS = frozenset({"exports", "module.exports"})
# What may bind a name by a computed one: a `with` statement or a direct `eval(...)`.
_DYNAMIC = re.compile(rb"\b(with)\s*\(|\b(eval)\s*\(")
# The space a binding of each kind takes; '' is both a type and a value.
_TYPE_KINDS = frozenset({"interface", "type"})
_IMPORT_KINDS = frozenset({"import", "import_alias", "default_import", "namespace_import"})
_BOTH_KINDS = _IMPORT_KINDS | {"class", "enum", "namespace", "enum_member"}


def _is(parent: Any, field: str, node: Any) -> bool:
    return bool(parent.child_by_field_name(field) == node)


def _text(node: Any) -> str:
    """A node's text, as the tree holds its source."""
    return bytes(node.text or b"").decode("utf-8", "replace")


def _unwrap(node: Any) -> Any:
    """`node` without the parentheses, `await`, `!` or type assertion around it."""
    while node is not None and node.type in _WRAPPERS:
        node = node.named_children[0] if node.named_children else None
    return node


def _outer(node: Any) -> Any:
    """The node an expression is the value of, past the wrappers around it."""
    parent = node.parent
    while parent is not None and parent.type in _WRAPPERS:
        parent = parent.parent
    return parent


# ---------------------------------------------------------------------------- scopes


def _kind(node: Any) -> ScopeKind | None:
    """The kind of scope `node` opens; None for a node that opens none."""
    t = node.type
    if t == "program":
        return "module"
    if t in _FUNCTIONS:
        return "function"
    if t in _CLASSES:
        return "class"
    if t in _OBJECTS:
        return "object"
    if t == "type_alias_declaration":
        return "annotation"
    if t == "type_parameters":
        return "annotation" if _type_params(node.parent) == node else None
    if t in _NAMESPACES:
        return "block"
    if t == "statement_block" and _merged(node):
        return None
    return "block" if t in _BLOCKS else None


def _merged(block: Any) -> bool:
    """Whether a statement block is the body of a function, a `catch` clause or a
    namespace, whose node is its scope."""
    parent = block.parent
    return parent is not None and parent.type in _MERGED_BODIES and _is(parent, "body", block)


def _type_params(node: Any) -> Any:
    """A generic class's or interface's `type_parameters`, the node of the annotation
    scope around its body and bases; None for any other node, or one without them."""
    if node is None or node.type not in _GENERIC:
        return None
    return node.child_by_field_name("type_parameters")


def _inside(scope: Any, child: Any, hoist: bool) -> bool:
    """Whether `child`, a child of the scope node `scope`, runs in its scope. A `var`
    binding (`hoist`) passes the block scopes to its function's."""
    t = scope.type
    if t in _BLOCKS:
        return not hoist
    if t in _FUNCTION_DECLS or t in _SIGNATURES or t == "method_definition":
        return not _is(scope, "name", child)  # a computed name is read around it too
    if t in _CLASS_FIELDS:
        return _is(scope, "value", child)
    if t == "class":
        return _is(scope, "body", child) or _is(scope, "name", child)
    if t in _CLASSES or t in _NAMESPACES:
        return _is(scope, "body", child)
    if t == "object":  # a value or a computed key is read around the object
        return bool(child.type == "method_definition")
    if t == "type_alias_declaration":
        return _is(scope, "type_parameters", child) or _is(scope, "value", child)
    return True


def enclosing(node: Any) -> Any:
    """The scope node a lookup from `node` starts in; None at the program. A declaration's
    name binds around it, a function or class expression's inside it; a class's bases
    are read around it, or in the annotation scope of its type parameters when it has
    them, whose node is its `type_parameters` and which holds the class's own scope; a
    `var` binds in its function."""
    if (params := _type_params(node)) is not None:
        return params
    holder = node.parent  # an annotation scope's own lookup starts outside its class
    child = holder if holder is not None and _type_params(holder) == node else node
    hoist = _hoisted(node)
    while (parent := child.parent) is not None:
        kind = _kind(parent)
        if kind is not None and _inside(parent, child, hoist):
            return None if kind == "module" else parent
        if child.type in _HERITAGE and (params := _type_params(parent)) is not None:
            return params
        child = parent
    return None


def _hoisted(node: Any) -> bool:
    """Whether `node` is a name a `var` declares."""
    if node.type not in ("identifier", "shorthand_property_identifier_pattern"):
        return False
    target = _binder(node)
    return target is not None and _binding_kind(*target) == (True, "var")


def scope_info(node: Any, source: bytes) -> ScopeInfo:
    """What a scope node says about its scope: a class's, an interface's or an enum's
    name and bases, a function's or method's name and `this` receiver, an object
    literal's name (the variable or key it is the value of), a namespace's name; for the
    program, whether a `with` or a direct `eval` may bind names no token shows, and for
    an ambient module or an augmentation, that its declarations merge into bindings no
    fact of the file reads (`_augments`): either makes every occurrence a site."""
    t, kind = node.type, _kind(node)
    if t == "program":
        return ScopeInfo("module", dynamic=_dynamic(node, source))
    if t in _FUNCTIONS:
        name = node.child_by_field_name("name") if t not in _CLASS_FIELDS else None
        named = name is not None and name.type in ("identifier", "property_identifier")
        method = t in ("method_definition", "class_static_block") or t in _CLASS_FIELDS
        return ScopeInfo(
            "function",
            owner=name if named else None,
            receiver="this" if method else "",
            arrow=t == "arrow_function",
        )
    if t in _CLASSES:
        return ScopeInfo("class", owner=_class_name(node), bases=_bases(node, source))
    if t in _OBJECTS:
        return ScopeInfo("object", owner=_object_name(node))
    if t in _NAMESPACES:
        # `namespace A.B {}` is owned by its dotted name, as the index names its members
        name = node.child_by_field_name("name")
        named = name is not None and name.type in ("identifier", "nested_identifier")
        return ScopeInfo("block", owner=name if named else None, dynamic=_augments(node))
    assert kind is not None
    return ScopeInfo(kind, dynamic=_augments(node))


def _augments(node: Any) -> bool:
    """Whether a scope node declares into bindings outside its file: an ambient module or
    a module augmentation (`declare module "./m" { interface Foo {} }` merges into the
    `Foo` that `./m` exports), or a global augmentation (`declare global {}`)."""
    if node.type == "module":
        name = node.child_by_field_name("name")
        return name is not None and name.type == "string"
    # a block is never the tree's root
    return bool(node.type == "statement_block" and node.parent.type == "ambient_declaration")


def _class_name(node: Any) -> Any:
    """The node of the name a class is indexed by: its own, or for a class expression
    a variable is declared with, the variable's (`const Foo = class Bar {}` is `Foo`)."""
    holder = _outer(node) if node.type == "class" else None
    if holder is not None and holder.type == "variable_declarator":
        name = holder.child_by_field_name("name")
        if name is not None and name.type == "identifier":
            return name
    return node.child_by_field_name("name")


def _object_name(node: Any) -> Any:
    """The node of the name an object literal's members are indexed under: the variable
    it declares, or the key of the pair it is the value of; None otherwise."""
    holder = _outer(node) if node.type == "object" else None
    if holder is None:
        return None
    field = {"variable_declarator": "name", "pair": "key"}.get(holder.type)
    name = holder.child_by_field_name(field) if field is not None else None
    return name if name is not None and name.type in ("identifier", "property_identifier") else None


def _bases(node: Any, source: bytes) -> tuple[str, ...]:
    """A class's or interface's bases as written, without their type arguments: what it
    extends and implements."""
    out: list[str] = []
    for clause in node.named_children:
        if clause.type not in _HERITAGE:
            continue
        for part in clause.named_children:
            # TypeScript wraps a class's bases in `extends_clause` and `implements_clause`;
            # JavaScript puts the one base straight under `class_heritage`
            items = part.named_children if part.type.endswith("_clause") else [part]
            out += [_base(b, source) for b in items if b.type not in ("type_arguments", "comment")]
    return tuple(out)


def _base(node: Any, source: bytes) -> str:
    if node.type == "generic_type":
        node = node.child_by_field_name("name")
    return node_text(node, source)


def _dynamic(root: Any, source: bytes) -> bool:
    """Whether the file holds a `with` statement or a direct `eval(...)` call."""
    for m in _DYNAMIC.finditer(source):
        group = m.lastindex or 0  # the one alternative that matched
        node = root.descendant_for_byte_range(m.start(group), m.end(group))
        if node is None:
            continue
        if group == 1:
            hit = node.type == "with_statement" or (
                node.parent is not None and node.parent.type == "with_statement"
            )
        else:
            call = node.parent
            hit = node.type == "identifier" and call.type == "call_expression"
            hit = hit and _is(call, "function", node)
        if hit:
            return True
    return False


# ---------------------------------------------------------------------------- roles


def _binder(node: Any) -> tuple[Any, Any] | None:
    """(the node a name in patterns is bound by, the child of it the patterns sit in):
    through object, array, rest and defaulted patterns, as a value and never as a key or
    a default. None when `node` stands in no binding position of a pattern."""
    child = node
    while (parent := child.parent) is not None:
        t = parent.type
        if t == "pair_pattern" and not _is(parent, "value", child):
            return None
        if t in ("assignment_pattern", "object_assignment_pattern") and not _is(
            parent, "left", child
        ):
            return None
        if t not in _PATTERNS:
            return parent, child
        child = parent
    return None


def _binding_kind(holder: Any, child: Any) -> tuple[bool, VarKind | None]:
    """(whether `child` of `holder` is bound by a declaration or an assignment, the kind
    of variable a declaration binds; None for an assignment, which binds no variable)."""
    t = holder.type
    if t == "variable_declarator" and _is(holder, "name", child):
        decl = holder.parent
        if decl.type == "variable_declaration":
            return True, "var"
        return True, "let" if _text(decl.child_by_field_name("kind")) == "let" else "const"
    if t == "formal_parameters":
        return True, "param"
    if (t in _PARAMETERS and _is(holder, "pattern", child)) or (
        t == "arrow_function" and _is(holder, "parameter", child)
    ):
        return True, "param"
    if t == "catch_clause" and _is(holder, "parameter", child):
        return True, "catch"
    if t == "for_in_statement" and _is(holder, "left", child):
        kind = holder.child_by_field_name("kind")
        word = _text(kind) if kind is not None else ""
        return (
            True,
            "var" if word == "var" else "let" if word == "let" else "const" if word else None,
        )
    if t == "assignment_expression" and _is(holder, "left", child):
        return True, None
    return False, None


def _loaded(holder: Any) -> bool:
    """Whether what `holder` binds is a module `require` or `import()` loads, or a member
    of one: a declarator's value (`require("./m").Foo`), or a parameter of the callback a
    dynamic import's promise passes the module to (`import("./m").then((m) => m.Foo)`)."""
    if holder.type != "variable_declarator":
        return _module_callback(holder)
    value = _unwrap(holder.child_by_field_name("value"))
    while value is not None and value.type == "member_expression":
        value = _unwrap(value.child_by_field_name("object"))
    return _loader_call(value)


def _module_callback(holder: Any) -> bool:
    """Whether `holder`, a function's parameter list, one of its parameters or an arrow
    function with a lone parameter, is of the first argument of `.then(...)` on a
    `require` or `import()` call, which passes that function the module."""
    fn = holder.parent if holder.type in _PARAMETERS else holder
    fn = fn.parent if fn.type == "formal_parameters" else fn
    args = _outer(fn)
    if args is None or args.type != "arguments":
        return False
    first = next(c for c in args.named_children if c.type not in _TEXT_TYPES)
    if _unwrap(first) != fn:
        return False
    then = _unwrap(args.parent.child_by_field_name("function"))
    return (
        then is not None
        and then.type == "member_expression"
        and _text(then.child_by_field_name("property")) == "then"
        and _loader_call(_unwrap(then.child_by_field_name("object")))
    )


def _loader_call(node: Any) -> bool:
    """Whether `node` is a call of `require` or a dynamic `import(...)`."""
    if node is None or node.type != "call_expression":
        return False
    fn = node.child_by_field_name("function")
    return fn is not None and (fn.type == "import" or _text(fn) in _LOADERS)


def _commonjs_object(obj: Any) -> bool:
    """Whether a member's object is a CommonJS module's exports or a loaded module:
    `exports.X`, `module.exports.X`, `require("./m").X`."""
    obj = _unwrap(obj)
    return obj is not None and (_text(obj) in _EXPORTS or _loader_call(obj))


def _exports_value(obj: Any) -> bool:
    """Whether an object literal is assigned to `module.exports` or `exports`."""
    holder = _outer(obj)
    return (
        holder is not None
        and holder.type == "assignment_expression"
        and _text(holder.child_by_field_name("left")) in _EXPORTS
    )


def _declared(node: Any) -> tuple[Role, VarKind | None] | None:
    """A name a declaration, a parameter list, a `catch` or a `for` head binds, through
    any patterns: (`decl`, its kind), or `commonjs` for a variable a loaded module's
    member binds; (`ref`, None) for an assignment's target; None elsewhere."""
    found = _binder(node)
    if found is None:
        return None
    bound, kind = _binding_kind(*found)
    if not bound:
        return None
    if kind is None:
        return "ref", None
    return ("commonjs" if _loaded(found[0]) else "decl"), kind


def _import_role(parent: Any, node: Any) -> tuple[Role, VarKind | None]:
    """`A` of `import { A }` binds A; of `import { A as B }` names the module's export,
    whose alias binds."""
    if _is(parent, "alias", node):
        return "decl", "import_alias"
    if parent.child_by_field_name("alias") is not None:
        return "import_spec", None
    return "decl", "import"


def _export_role(parent: Any, node: Any) -> tuple[Role, VarKind | None]:
    """`A` of `export { A }` reads the local A; of `export { A } from "./m"` re-exports the
    module's; of `export { A as B } from "./m"` names the module's export. An alias is
    the public name."""
    if _is(parent, "alias", node):
        return "key", None
    stmt = _statement(parent)
    if stmt is None or stmt.child_by_field_name("source") is None:
        return "export_spec", None
    return (
        "import_spec" if parent.child_by_field_name("alias") is not None else "reexport_spec"
    ), None


def _nested_role(parent: Any, node: Any) -> tuple[Role, VarKind | None]:
    """`A.B` of a namespace path: A is read, B is a member of it."""
    return ("ref" if parent.named_children[0] == node else "member"), None


def _jsx_tag_role(parent: Any, node: Any) -> tuple[Role, VarKind | None] | None:
    """A JSX tag that starts with a lowercase letter (`<title>`) names an element by a
    string, as `createElement("title")`, and reads no variable; any other tag reads its
    variable (`<Title>`)."""
    if not _is(parent, "name", node):
        return None
    return ("string", None) if intrinsic(_text(node)) else None


_IDENT_RULES: dict[str, Callable[[Any, Any], tuple[Role, VarKind | None] | None]] = {
    **dict.fromkeys(ELEMENT_TAGS, _jsx_tag_role),
    # JSX passes a namespaced name to `createElement` as a string too
    "jsx_namespace_name": lambda parent, node: ("string", None),
    "import_specifier": _import_role,
    "export_specifier": _export_role,
    "import_clause": lambda parent, node: ("decl", "default_import"),
    "namespace_import": lambda parent, node: ("decl", "namespace_import"),
    "namespace_export": lambda parent, node: ("key", None),
    "import_require_clause": lambda parent, node: ("commonjs", "const"),
    "nested_identifier": _nested_role,
}


def role(node: Any) -> tuple[Role, VarKind | None]:
    """(role, variable kind) of an identifier token; the kind is None unless it binds."""
    parent = node.parent
    t, pt = node.type, parent.type
    if t == "statement_identifier":
        return "label", None
    if pt in _DECL_NAMES and _is(parent, "name", node):
        return "decl", _DECL_NAMES[pt]
    if t == "property_identifier":
        return _property_role(parent, node)
    if t == "shorthand_property_identifier":  # `{ Foo }` reads Foo, keyed by its name
        return ("commonjs" if _exports_value(parent) else "shorthand"), None
    if t == "shorthand_property_identifier_pattern":
        return _shorthand_pattern_role(node)
    if t == "type_identifier":
        return ("member" if pt == "nested_type_identifier" else "type_ref"), None
    rule = _IDENT_RULES.get(pt)
    found = rule(parent, node) if rule is not None else None
    if found is None:
        found = _declared(node)
    return found if found is not None else ("ref", None)


def _property_role(parent: Any, node: Any) -> tuple[Role, VarKind | None]:
    """A property name: a member read through its object, a member a body declares, an
    enum's member, an object literal's key, or a pattern's key, which reads the member of
    the value it destructures."""
    pt = parent.type
    if pt == "member_expression":
        obj = parent.child_by_field_name("object")
        return ("commonjs" if _commonjs_object(obj) else "member"), None
    if pt == "enum_body" or (pt == "enum_assignment" and _is(parent, "name", node)):
        return "decl", "enum_member"
    field = _MEMBER_NAMES.get(pt)
    if field is not None and _is(parent, field, node):
        return "decl", "member"
    if pt == "pair":
        return ("commonjs" if _exports_value(parent.parent) else "key"), None
    if pt == "pair_pattern":
        target = _binder(parent)
        return ("commonjs" if target is not None and _loaded(target[0]) else "member"), None
    return "key", None


def _shorthand_pattern_role(node: Any) -> tuple[Role, VarKind | None]:
    """`{ Foo }` in a pattern binds Foo and reads the member Foo of the value it
    destructures: a declaration's binds a variable, as a `member` its key names; an
    assignment's writes the variable its name finds (`pattern`)."""
    found = _declared(node)
    if found is None or found[1] is None:
        return "pattern", None
    return ("commonjs" if found[0] == "commonjs" else "member"), found[1]


def space(role: Role, kind: VarKind | None) -> str:
    """The namespace a binding of `kind` takes, or a read in `role` finds: `type`,
    `value`, '' for both (an enum's member is both, as TypeScript reads it), or `member`,
    which no read finds."""
    if kind is None:
        return {"type_ref": "type", "export_spec": ""}.get(role, "value")
    if kind == "member":
        return "member"
    if kind in _TYPE_KINDS:
        return "type"
    return "" if kind in _BOTH_KINDS else "value"


def redirect(node: Any) -> str:
    """JavaScript has no `global` or `nonlocal`."""
    return ""


def is_call(node: Any, role: Role) -> bool:
    """Whether the token, or the member it ends, is called or constructed."""
    callee = node.parent if role == "member" and node.parent.type == "member_expression" else node
    holder = callee.parent
    if holder is None:
        return False
    if holder.type == "call_expression":
        return _is(holder, "function", callee)
    return holder.type == "new_expression" and _is(holder, "constructor", callee)


def root_name(node: Any, source: bytes) -> str:
    """The name a receiver expression starts from: its leftmost identifier, `this` or
    `super`, or the callee of a call or a `new` in it (`new C().x` -> `C`); '' for
    anything else."""
    while node is not None:
        node = _unwrap(node)
        if node is None:
            return ""
        if node.type in ("identifier", "this", "super"):
            return node_text(node, source)
        field = _RECEIVER_PARTS.get(node.type)
        if field is None:
            return (
                node_text(node.named_children[0], source)
                if node.type == "nested_identifier"
                else ""
            )
        node = node.child_by_field_name(field)
    return ""


def _callee(node: Any, source: bytes) -> str:
    """The callee of a call or the class of a `new`; '' for any other node."""
    node = _unwrap(node)
    field = {"call_expression": "function", "new_expression": "constructor"}.get(
        node.type if node is not None else ""
    )
    callee = node.child_by_field_name(field) if field is not None else None
    return node_text(callee, source) if callee is not None else ""


def receiver(node: Any, role: Role, source: bytes) -> tuple[str, str, str]:
    """(receiver as written, its root name, the callee when it is a call or a `new`) of
    a member token; a type's namespace path for `M.Foo` in a type; the value a
    declaration's pattern destructures for its key (`m` of `const { Foo } = m`); none
    for a key of a nested pattern, a parameter's or an assignment's."""
    parent = node.parent
    if role != "member":
        return "", "", ""
    if parent.type in ("nested_type_identifier", "nested_identifier"):
        prefix = source[parent.start_byte : node.start_byte].decode("utf-8", "replace")
        return prefix.rstrip(". "), root_name(parent.named_children[0], source), ""
    obj = (
        parent.child_by_field_name("object")
        if parent.type == "member_expression"
        else _destructured(node)
    )
    if obj is None:
        return "", "", ""
    return node_text(obj, source), root_name(obj, source), _callee(obj, source)


def _destructured(key: Any) -> Any:
    """The value a key of a declaration's own object pattern reads a member of; None for
    a key of any other pattern."""
    pattern = key.parent
    if pattern.type in ("pair_pattern", "object_assignment_pattern"):
        pattern = pattern.parent
    holder = pattern.parent if pattern.type == "object_pattern" else None
    if holder is None or holder.type != "variable_declarator" or not _is(holder, "name", pattern):
        return None
    return holder.child_by_field_name("value")


def loop_end(node: Any) -> int:
    """A JavaScript read finds a binding of its scope wherever the binding stands."""
    return 0


def in_annotation(node: Any) -> bool:
    """A TypeScript type is read with every binding of its scope in effect."""
    return False


def scope_head(node: Any) -> Any:
    """The class, interface, enum, function or object literal whose name holds `node`,
    or the class or interface whose bases hold it; None otherwise."""
    parent = node.parent
    if parent is None:
        return None
    if (parent.type in _CLASSES or parent.type in _FUNCTIONS) and _is(parent, "name", node):
        return parent
    if parent.type == "variable_declarator" and _is(parent, "name", node):
        value = _unwrap(parent.child_by_field_name("value"))
        return value if value is not None and value.type in ("class", "object") else None
    child = node
    while (parent := child.parent) is not None and _kind(parent) is None:
        if parent.type in _HERITAGE:
            return parent.parent
        child = parent
    return None


def _string_value(node: Any, source: bytes) -> str:
    """The text between a string's quotes."""
    if node is None or node.type not in _STRINGS or len(node.children) < 2:
        return ""
    return source[node.children[0].end_byte : node.children[-1].start_byte].decode(
        "utf-8", "replace"
    )


def _statement(node: Any) -> Any:
    """The import or export statement a specifier stands in."""
    while node is not None and node.type not in ("import_statement", "export_statement"):
        node = node.parent
    return node


def import_spec(node: Any, source: bytes) -> str:
    """The module an `import_spec` or a `reexport_spec` names; the public name an alias
    gives an `export_spec` (`B` of `export { A as B }`), '' without one; `export` for
    the key an export makes public (`B` there, `N` of `export * as N from`)."""
    parent = node.parent
    if parent.type == "namespace_export" or (
        parent.type == "export_specifier" and _is(parent, "alias", node)
    ):
        return "export"
    stmt = _statement(node)
    source_node = stmt.child_by_field_name("source") if stmt is not None else None
    if source_node is not None:
        return _string_value(source_node, source)
    alias = parent.child_by_field_name("alias") if parent.type == "export_specifier" else None
    return node_text(alias, source) if alias is not None else ""


# ---------------------------------------------------------------------------- bindings


def binding(node: Any, kind: VarKind, source: bytes) -> Binding:
    """What a binding token says about its variable: an import's module and name, a
    variable's or a parameter's type (its annotation, or the class a `const` is
    constructed from), and whether an `export` statement exports it under its name
    (`_exported`). A `let` or `var` may be assigned another class's object later, which
    binds nothing, so only its annotation types it."""
    if kind in _IMPORT_KINDS:
        stmt = _statement(node)
        spec = _string_value(stmt.child_by_field_name("source"), source) if stmt else ""
        imported = {
            "import": node_text(node, source),
            "default_import": "default",
            "namespace_import": "",
        }.get(kind)
        if imported is None:  # an alias: the name of its specifier
            imported = node_text(node.parent.child_by_field_name("name"), source)
        return Binding(module_spec=spec, imported=imported)
    parent = node.parent
    if kind == "param" and parent.type in _PARAMETERS:
        return Binding(value_type=_annotation(parent.child_by_field_name("type"), source))
    exported = _exported(node)
    if kind in ("const", "let", "var") and parent.type == "variable_declarator":
        typed = _annotation(parent.child_by_field_name("type"), source)
        value = parent.child_by_field_name("value")
        constructed = _constructed(value, source) if kind == "const" else ""
        return Binding(value_type=typed or constructed, exported=exported)
    return Binding(exported=exported)


def _exported(node: Any) -> bool:
    """Whether the declaration a binding token names stands in an `export` statement of
    the scope it binds in, which exports it under its name: `export class Foo`,
    `export const { Foo } = o`; not `export default class Foo`, whose public name is
    `default`, nor a function expression's own name in an exported value."""
    scope, holder = enclosing(node), node.parent
    while holder is not None and holder != scope:
        if holder.type == "export_statement":
            return not any(c.type == "default" for c in holder.children)
        holder = holder.parent
    return False


def _constructed(value: Any, source: bytes) -> str:
    """The class a `new` of a dotted name makes (`new C()`, `new mod.C()`); '' otherwise."""
    value = _unwrap(value)
    if value is None or value.type != "new_expression":
        return ""
    return _dotted(value.child_by_field_name("constructor"), source)


def _dotted(node: Any, source: bytes) -> str:
    """The text of an identifier or of a chain of members of one, as one dotted name."""
    if node is None or node.type not in ("identifier", "member_expression"):
        return ""
    text = node_text(node, source)
    return text if re.fullmatch(r"[$\w]+(?:\.[$\w]+)*", text) else ""


def _annotation(node: Any, source: bytes) -> str:
    """The class a type annotation names: `C`, `mod.C`, `C<T>`, or `C | undefined` and
    `C | null`."""
    if node is None:
        return ""
    if node.type == "type_annotation":
        return _annotation(node.named_children[0] if node.named_children else None, source)
    if node.type == "type_identifier":
        return node_text(node, source)
    if node.type == "nested_type_identifier":
        return node_text(node, source).replace(" ", "")
    if node.type == "generic_type":
        return _annotation(node.child_by_field_name("name"), source)
    if node.type == "union_type":
        parts = [p for p in node.named_children if not _nothing(p)]
        return _annotation(parts[0], source) if len(parts) == 1 else ""
    return ""


def _nothing(node: Any) -> bool:
    """`undefined` or `null` in a union type."""
    if node.type == "literal_type":
        node = node.named_children[0] if node.named_children else node
    return node.type in ("undefined", "null")


def bound_at(node: Any, kind: VarKind) -> int:
    """A JavaScript binding answers every read of its scope, wherever it stands."""
    return 0


def conditional(node: Any, kind: VarKind) -> bool:
    """A JavaScript read resolves to its scope's binding wherever the binding runs."""
    return False


# ---------------------------------------------------------------------------- literals


def literal(node: Any, name: str, source: bytes, start: int) -> TextMatch:
    """What the match of `name` at byte `start`, which is no identifier token, is: inside
    a string or a template's text, a comment, JSX text, a private name (`#name`, another
    name), or other text (a regular expression). A string's `call_name` is the callee
    of the closest call it is an argument of, `[]` for a subscript's key and `in` for
    the left of an `in` test."""
    if (text_role := _TEXT_TYPES.get(node.type)) is not None:
        return TextMatch(text_role)
    if node.type == "private_property_identifier":
        return TextMatch("label")
    string = node
    while string is not None and string.type in _STRING_PARTS and string.type not in _STRINGS:
        string = string.parent
    if string is None or string.type not in _STRINGS:
        return TextMatch("text")
    content = _string_value(string, source)
    call_name = _lookup_callee(string, source)
    return TextMatch("string_exact" if content == name else "string", call_name)


def _lookup_callee(string: Any, source: bytes) -> str:
    """`[]` for the key of a subscript, `in` for the left of an `in` test, else the
    callee of the closest call the string is an argument of."""
    parent = string.parent
    if parent.type == "subscript_expression" and _is(parent, "index", string):
        return "[]"
    if parent.type == "binary_expression" and _is(parent, "left", string):
        op = parent.child_by_field_name("operator")
        if op is not None and _text(op) == "in":
            return "in"
    node = string
    while (node := node.parent) is not None and _kind(node) is None:
        if node.type in ("call_expression", "new_expression"):
            return _callee(node, source)
    return ""


def star_imports(root: Any, source: bytes) -> tuple[str, ...]:
    """The module, as written, of each module-level `export * from "m"`; one that names
    the re-export (`export * as N from "m"`) is no star."""
    out: list[str] = []
    for node in root.named_children:
        src = node.child_by_field_name("source") if node.type == "export_statement" else None
        named = any(c.type in ("export_clause", "namespace_export") for c in node.named_children)
        if src is not None and not named:
            out.append(_string_value(src, source))
    return tuple(out)


# Every module specifier a source may write, as the ingest reads its includes: an
# import's or a re-export's `from "m"`, a bare `import "m"`, `require("m")` and `import("m")`.
# One in a comment or a string matches too; it only explains more includes away.
_SPECS = re.compile(rb"""\b(?:from|import|require)\s*\(?\s*(["'])([^"'\n]+)\1""")


def module_specs(source: bytes) -> tuple[str, ...]:
    """The module specifiers `source` may write, whatever they import: the include an
    alias specifier matches must be no other's (`modules._typescript`)."""
    return tuple(dict.fromkeys(m[2].decode("utf-8", "replace") for m in _SPECS.finditer(source)))


# ---------------------------------------------------------------------------- resolve


def resolve(
    name: str,
    chain: Sequence[Scope],
    find: Callable[[int, str, int], int],
    redirected: Callable[[int, str], str],
    at: int,
) -> int:
    """The variable `name` resolves to, -1 when free (a global, or undefined): the
    innermost scope of `chain` that binds it, whatever the binding's position, since a
    function declaration is hoisted and a `let` read before its binding fails. `find`
    holds the read's namespace (`space`)."""
    for s in chain:
        var = find(s.id, name, -1)
        if var >= 0:
            return var
    return -1
