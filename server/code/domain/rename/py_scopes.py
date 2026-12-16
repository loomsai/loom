"""Python's rules for a rename plan's facts: the role each identifier token plays, the
scope a lookup from it starts in, and how a name resolves (LEGB, class bodies read by
position and skipped by the scopes nested in them). Pure: tree-sitter nodes arrive as
arguments, and `facts.file_facts` drives these functions over one file.

Every node type and field name the rules read is in `NODE_TYPES` and `FIELDS`, which
`tests/unit/test_code_rename_grammar_probe.py` checks against the loaded grammar: a
grammar upgrade that renames a node fails that test instead of dropping sites.
"""

from __future__ import annotations

import builtins
import re
from collections.abc import Callable, Sequence
from typing import Any

from server.code.domain.extract.treesitter import node_text
from server.code.domain.rename.facts import (
    ATTRIBUTE_LISTS,
    DOTTED_NAME,
    DYNAMIC_IMPORTS,
    Binding,
    Role,
    Scope,
    ScopeInfo,
    ScopeKind,
    TextMatch,
    VarKind,
)

IDENT_TYPES = frozenset({"identifier"})
BUILTINS = frozenset(dir(builtins))  # what a read no binding reaches may find
ELEMENT_TAGS: frozenset[str] = frozenset()  # no node names an element (`Occ.tag`)
# The nodes that always open a scope. A def's or class's `type_parameters` opens one too,
# the annotation scope of its type parameters (PEP 695); a type alias statement is the
# annotation scope of its own.
SCOPE_KINDS: dict[str, ScopeKind] = {
    "module": "module",
    "class_definition": "class",
    "function_definition": "function",
    "lambda": "function",
    "list_comprehension": "comprehension",
    "set_comprehension": "comprehension",
    "dictionary_comprehension": "comprehension",
    "generator_expression": "generator",
    "type_alias_statement": "annotation",
}
_GENERIC = frozenset({"function_definition", "class_definition"})
# Scopes whose code runs when the statement around them does: a read through them alone
# sees, in a class or module body, only the bindings made before it.
_EAGER = frozenset({"class", "module", "annotation", "comprehension"})
# Containers an assignment, `for`, `with`, `except` or `del` target can nest a name in.
_PATTERNS = frozenset(
    "pattern_list tuple_pattern list_pattern list_splat_pattern tuple list"
    " parenthesized_expression expression_list".split()
)
_PARAMETER_LISTS = frozenset({"parameters", "lambda_parameters", "typed_parameter"})
_DEFAULTED = frozenset({"default_parameter", "typed_default_parameter"})
_ANNOTATED = _DEFAULTED | {"typed_parameter"}
_IMPORTS = frozenset({"import_statement", "import_from_statement", "aliased_import"})
# Module-level statements whose blocks still run at module scope (`except*` parses as an
# `except_clause`).
_COMPOUND = frozenset(
    "block if_statement elif_clause else_clause try_statement except_clause"
    " finally_clause with_statement for_statement while_statement match_statement"
    " case_clause".split()
)
# What a literal on the right of `x = ...` makes `x`, for typing its members.
_LITERAL_TYPES = {
    "list": "list",
    "list_comprehension": "list",
    "dictionary": "dict",
    "dictionary_comprehension": "dict",
    "set": "set",
    "set_comprehension": "set",
    "tuple": "tuple",
    "string": "str",
    "concatenated_string": "str",
    "integer": "int",
    "float": "float",
    "true": "bool",
    "false": "bool",
}
_STRING_PARTS = frozenset({"string_content", "escape_sequence", "interpolation", "string"})
# The child a receiver's root name is read from, by the receiver's node type.
_RECEIVER_PARTS = {"attribute": "object", "call": "function", "subscript": "value"}
# What a module-level `__all__` statement may nest an exported name in, and the methods
# that add to it.
_ALL_PARTS = frozenset(
    "list tuple set expression_list parenthesized_expression binary_operator"
    " conditional_expression".split()
)
_ALL_METHODS = frozenset({"__all__.extend", "__all__.append", "__all__.insert"})
_LOOPS = frozenset({"for_statement", "while_statement"})
# Statements and expressions that may run a part of themselves or none: a binding
# in one may leave its name unbound.
_BRANCHES = frozenset(
    "if_statement elif_clause else_clause try_statement except_clause finally_clause"
    " for_statement while_statement with_statement match_statement case_clause"
    " boolean_operator conditional_expression".split()
)
_OTHER_TYPES = frozenset(
    "call argument_list keyword_argument attribute subscript dotted_name relative_import"
    " wildcard_import decorated_definition named_expression assignment"
    " augmented_assignment for_statement for_in_clause as_pattern as_pattern_target"
    " delete_statement global_statement nonlocal_statement type generic_type"
    " type_parameter constrained_type splat_type binary_operator none splat_pattern"
    " dictionary_splat_pattern comment dictionary_splat case_pattern"
    " keyword_pattern future_import_statement pair conditional_expression".split()
)
NODE_TYPES = IDENT_TYPES.union(
    SCOPE_KINDS,
    _GENERIC,
    _PATTERNS,
    _PARAMETER_LISTS,
    _DEFAULTED,
    _IMPORTS,
    _COMPOUND,
    _LITERAL_TYPES,
    _ALL_PARTS,
    _BRANCHES,
    _LOOPS,
    _STRING_PARTS,
    _RECEIVER_PARTS,
    _OTHER_TYPES,
)
FIELDS = frozenset(
    "name body parameters type_parameters return_type superclasses value type left right"
    " function object attribute module_name arguments subscript key".split()
).union(_RECEIVER_PARTS.values())
# Calls whose string argument is a type: annotations by another spelling.
_FORWARD_REFS = frozenset({"cast", "TypeVar", "TypeAliasType"})
# Calls, by their callee's last segment, whose first argument names the type they make,
# as `Foo = namedtuple("Foo", ...)` does; their other arguments name its fields or
# members. The builtin `type` counts only by that name.
_TYPE_MAKERS = frozenset(
    "namedtuple NamedTuple NewType TypedDict Enum IntEnum StrEnum Flag IntFlag TypeVar"
    " ParamSpec TypeVarTuple TypeAliasType make_dataclass make_class create_model".split()
)
_STAR = re.compile(rb"\bimport(?:\s|\\)*\*")  # a backslash may continue it onto the star's line
# What may bind a name by a computed one anywhere in a file (`_dynamic`): a call of `exec`
# or `eval` (a walrus binds), of `setattr`, or of what returns a namespace's dict, bare or
# through `builtins`; a use of an object's `__dict__` or a frame's `f_globals` or
# `f_locals`; and the module looked up by its own name (`sys.modules[__name__]`,
# `sys.modules.get(__name__)`).
_DYNAMIC = re.compile(
    rb"\b(exec|eval|globals|vars|locals|setattr)\s*\(|\b(__dict__|f_globals|f_locals)\b"
    rb"|\bmodules\s*\[\s*(__name__)\s*\]|\bmodules\s*\.\s*get\s*\(\s*(__name__)\b"
)
_BUILTINS_MODULES = frozenset({"builtins", "__builtins__"})


def _is(parent: Any, field: str, node: Any) -> bool:
    return bool(parent.child_by_field_name(field) == node)


# ---------------------------------------------------------------------------- scopes


def enclosing(node: Any) -> Any:
    """The scope node a lookup from `node` starts in; None at the module. A function's
    defaults and decorators, a class's decorators and a comprehension's first iterable
    run outside the scope node that holds them, and so do a function's annotations and a
    class's bases: in the annotation scope of its type parameters when it has them
    (PEP 695), whose node is its `type_parameters`. That scope holds the def's or
    class's own scope, and a type alias statement's holds its parameters and value."""
    if (params := _type_params(node)) is not None:
        return params
    holder = node.parent  # an annotation scope's own lookup starts outside its def or class
    child = holder if holder is not None and _type_params(holder) == node else node
    outside = annotated = in_params = False
    first_iter = None
    while (parent := child.parent) is not None:
        t = parent.type
        if t in _DEFAULTED and _is(parent, "value", child):
            outside = True
        elif t in _ANNOTATED and _is(parent, "type", child):
            outside = annotated = True
        elif t == "for_in_clause" and _is(parent, "right", child):
            first_iter = parent
        elif t == "type_parameter":
            if _type_params(parent.parent) == parent:
                return parent
            in_params = True
        elif t in SCOPE_KINDS:
            scope = _runs_in(parent, child, outside, annotated, in_params, first_iter)
            if scope is not None:
                return None if scope.type == "module" else scope
            outside = annotated = in_params = False
            first_iter = None
        child = parent
    return None


def _type_params(node: Any) -> Any:
    """A def's or class's `type_parameters`, the node of its annotation scope; None for
    any other node, or one without them."""
    return node.child_by_field_name("type_parameters") if node.type in _GENERIC else None


def _runs_in(
    scope: Any, child: Any, outside: bool, annotated: bool, in_params: bool, first_iter: Any
) -> Any:
    """The scope node `child` of the scope node `scope` evaluates in: `scope`, the
    annotation scope of its type parameters, or None for the scope around it. Between
    them lie a default or an annotation (`outside`), an annotation (`annotated`), or a
    type parameter list (`in_params`)."""
    t = scope.type
    if t == "module":
        return scope
    if t in _GENERIC and (
        (annotated and _is(scope, "parameters", child))
        or _is(scope, "return_type", child)
        or _is(scope, "superclasses", child)
    ):
        return _type_params(scope)
    if t in ("function_definition", "lambda"):
        params = _is(scope, "parameters", child) and not outside
        return scope if params or _is(scope, "body", child) else None
    if t == "class_definition":
        return scope if _is(scope, "body", child) else None
    if t == "type_alias_statement":  # its name binds around it
        return scope if in_params or _is(scope, "right", child) else None
    clauses = [c for c in scope.named_children if c.type == "for_in_clause"]
    return None if first_iter is not None and child == first_iter == clauses[0] else scope


def scope_info(node: Any, source: bytes) -> ScopeInfo:
    """What a scope node says about its scope: its kind, a class's name and bases (a
    `*bases` splat as written), a function's name, method receiver and fixture mark, and
    for the module, whether the file's code may bind names no token shows (`_dynamic`)."""
    if node.type == "module":
        return ScopeInfo("module", dynamic=_dynamic(node, source))
    if node.type == "class_definition":
        supers = node.child_by_field_name("superclasses")
        bases = tuple(
            node_text(b, source)
            for b in (supers.named_children if supers is not None else ())
            if b.type not in ("keyword_argument", "dictionary_splat", "comment")
        )
        return ScopeInfo("class", owner=node.child_by_field_name("name"), bases=bases)
    if node.type == "function_definition":
        return ScopeInfo(
            "function",
            owner=node.child_by_field_name("name"),
            receiver=_method_receiver(node, source),
            fixture=_fixture(node, source) is not None,
            fixture_name=_fixture_name(node, source),
        )
    # a def's or class's `type_parameters`, the one scope node SCOPE_KINDS does not hold
    return ScopeInfo("annotation" if node.type == "type_parameter" else SCOPE_KINDS[node.type])


def _dynamic(module: Any, source: bytes) -> bool:
    """Whether the file's code may bind a name by a computed one anywhere: it calls
    `exec`, `eval`, `setattr`, `globals`, `vars` or `locals`, by that name or as an
    attribute of `builtins` or `__builtins__`, uses an object's `__dict__` or a frame's
    `f_globals` or `f_locals`, or looks its module up by name (`sys.modules[__name__]`,
    `sys.modules.get(__name__)`). A read of a namespace's dict counts too: code it is
    handed to may write it, and a class body's `locals()` is the class's own namespace."""
    for m in _DYNAMIC.finditer(source):
        group = m.lastindex or 0  # the one alternative that matched
        name = module.descendant_for_byte_range(m.start(group), m.end(group))
        if name is None or name.type != "identifier":
            continue  # in a string or a comment
        use = name.parent
        if group == 1:  # the builtin called, bare or through `builtins`, not `job.exec(...)`
            obj = use.child_by_field_name("object") if use.type == "attribute" else None
            callee = name if obj is None else use
            builtin = obj is None or node_text(obj, source) in _BUILTINS_MODULES
            call = callee.parent
            hit = builtin and call.type == "call" and _is(call, "function", callee)
        elif group == 2:  # a namespace's dict, read or written
            hit = True
        elif group == 3:  # `__name__` as the key of `modules[...]`
            hit = use.type == "subscript" and _is(use, "subscript", name)
        else:  # `__name__` as the argument of `modules.get(...)`
            hit = use.type == "argument_list"
        if hit:
            return True
    return False


def _decorators(fn: Any) -> list[Any]:
    holder = fn.parent
    return [] if holder.type != "decorated_definition" else holder.named_children[:-1]


def _method_receiver(fn: Any, source: bytes) -> str:
    """The first parameter of a method that is not static (`self`, `cls`), else ''."""
    holder = fn.parent.parent if fn.parent.type == "decorated_definition" else fn.parent
    if holder.type != "block" or holder.parent.type != "class_definition":
        return ""
    if any(
        node_text(d, source).lstrip("@").strip().endswith("staticmethod") for d in _decorators(fn)
    ):
        return ""
    params = fn.child_by_field_name("parameters").named_children
    first = params[0] if params else None
    if first is not None and first.type in ("typed_parameter", *_DEFAULTED):
        first = first.child_by_field_name("name") or first.named_children[0]
    return node_text(first, source) if first is not None and first.type == "identifier" else ""


# ---------------------------------------------------------------------------- roles


# (role, variable kind) of a token by its parent, or None to read it as a target or a ref.
_Rule = Callable[[Any, Any], "tuple[Role, VarKind | None] | None"]


def _decl(kind: VarKind) -> tuple[Role, VarKind | None]:
    return "decl", kind


def _name_decl(kind: VarKind) -> _Rule:
    return lambda parent, node: _decl(kind) if _is(parent, "name", node) else None


def _splat(parent: Any, node: Any) -> tuple[Role, VarKind | None] | None:
    return _decl("param") if parent.parent.type in _PARAMETER_LISTS else None


def _field_role(field: str, role: Role) -> _Rule:
    return lambda parent, node: (role, None) if _is(parent, field, node) else None


def _case_alias(parent: Any, node: Any) -> tuple[Role, VarKind | None] | None:
    in_case = parent.parent.type == "case_pattern" and parent.named_children[-1] == node
    return _decl("case") if in_case else None


def _declares_types(type_parameter: Any) -> bool:
    holder = type_parameter.parent
    if holder.type in _GENERIC:
        return True
    return holder.type == "generic_type" and _alias_left(holder.parent)


def _alias_left(node: Any) -> bool:
    return node.type == "type" and _is(node.parent, "left", node)


def _type_param(type_node: Any) -> bool:
    """Whether a `type` node is a parameter a def, class or alias declares."""
    holder = type_node.parent
    return holder.type == "type_parameter" and _declares_types(holder)


def _type_role(parent: Any, node: Any) -> tuple[Role, VarKind | None] | None:
    """`type T = ...` and the type parameters of a def, class or alias declare: `T`,
    `T: Bound` and `T: (A, B)` here, `*Ts` and `**P` by `_splat_type`."""
    holder = parent.parent
    if holder.type == "type_alias_statement" and _is(holder, "left", parent):
        return _decl("type")
    bounded = holder.type == "constrained_type" and holder.named_children[0] == parent
    return _decl("type") if _type_param(holder.parent if bounded else parent) else None


def _splat_type(parent: Any, node: Any) -> tuple[Role, VarKind | None] | None:
    return _decl("type") if _type_param(parent.parent) else None


def _generic_role(parent: Any, node: Any) -> tuple[Role, VarKind | None] | None:
    first = parent.named_children[0] == node
    return _decl("type") if first and _alias_left(parent.parent) else None


def _dotted_role(dotted: Any, node: Any) -> tuple[Role, VarKind | None]:
    holder, first = dotted.parent, dotted.named_children[0] == node
    t = holder.type
    if t == "import_statement":
        return _decl("import") if first else ("import_spec", None)
    if t == "import_from_statement" and not _is(holder, "module_name", dotted):
        return _decl("from_import")
    if t in _IMPORTS or t in ("relative_import", "future_import_statement"):
        return "import_spec", None  # a module path, or a feature `from __future__` turns on
    if t in ("case_pattern", "keyword_pattern") and dotted.named_child_count == 1:
        return _decl("case")  # a bare name in a pattern captures
    return ("ref", None) if first else ("member", None)


_ROLE_RULES: dict[str, _Rule] = {
    "function_definition": _name_decl("def"),
    "class_definition": _name_decl("class"),
    "parameters": lambda parent, node: _decl("param"),
    "lambda_parameters": lambda parent, node: _decl("param"),
    "typed_parameter": lambda parent, node: _decl("param"),
    "default_parameter": _name_decl("param"),
    "typed_default_parameter": _name_decl("param"),
    "list_splat_pattern": _splat,
    "dictionary_splat_pattern": _splat,
    "named_expression": _name_decl("walrus"),
    "dotted_name": _dotted_role,
    "aliased_import": lambda parent, node: _decl("import_alias"),
    "global_statement": lambda parent, node: ("ref", None),
    "nonlocal_statement": lambda parent, node: ("ref", None),
    "attribute": _field_role("attribute", "member"),
    "keyword_argument": _field_role("name", "kwarg"),
    "keyword_pattern": lambda parent, node: ("kwarg", None),
    "splat_pattern": lambda parent, node: _decl("case"),
    "as_pattern": _case_alias,
    "type": _type_role,
    "splat_type": _splat_type,
    "generic_type": _generic_role,
}


def role(node: Any) -> tuple[Role, VarKind | None]:
    """(role, variable kind) of an identifier token; the kind is None unless it binds."""
    parent = node.parent
    rule = _ROLE_RULES.get(parent.type)
    found = rule(parent, node) if rule is not None else None
    return found if found is not None else _target_role(node)


def _target_role(node: Any) -> tuple[Role, VarKind | None]:
    """A name an assignment, `for`, `with`, `except` or `del` binds, through any nesting
    of patterns; any other name reads."""
    child = node
    while (parent := child.parent).type in _PATTERNS:
        child = parent
    t = parent.type
    if t in ("assignment", "augmented_assignment") and _is(parent, "left", child):
        return "decl", "assign"
    if t in ("for_statement", "for_in_clause") and _is(parent, "left", child):
        return "decl", "for"
    if t == "as_pattern_target":
        return "decl", "except" if parent.parent.parent.type == "except_clause" else "with"
    if t == "delete_statement":
        return "decl", "del"
    return "ref", None


def space(role: Role, kind: VarKind | None) -> str:
    """Python binds one namespace: every read finds every binding."""
    return ""


def redirect(node: Any) -> str:
    """'global' or 'nonlocal' for a name such a statement lists, else ''."""
    t = node.parent.type
    return {"global_statement": "global", "nonlocal_statement": "nonlocal"}.get(t, "")


def is_call(node: Any, role: Role) -> bool:
    """Whether the token, or the attribute it ends, is the callee of a call."""
    callee = node.parent if role == "member" and node.parent.type == "attribute" else node
    return callee.parent.type == "call" and _is(callee.parent, "function", callee)


def root_name(node: Any, source: bytes) -> str:
    """The name a receiver expression starts from: its leftmost identifier, or the callee
    of a call in it (`C().x` -> `C`); '' for anything else."""
    while node is not None:
        if node.type == "identifier":
            return node_text(node, source)
        field = _RECEIVER_PARTS.get(node.type)
        if field is None:
            return ""
        node = node.child_by_field_name(field)
    return ""


def receiver(node: Any, role: Role, source: bytes) -> tuple[str, str, str]:
    """(receiver as written, its root name, the callee when it is a call) of a member
    token, and (the callee, '', '') of a keyword argument's."""
    parent = node.parent
    if role == "member" and parent.type == "attribute":
        obj = parent.child_by_field_name("object")
        callee = _callee(obj, source)
        return node_text(obj, source), root_name(obj, source), callee
    if role == "member":  # a dotted name in a pattern: `case pkg.Color.RED`
        prefix = source[parent.start_byte : node.start_byte].decode("utf-8", "replace")
        return prefix.rstrip("."), node_text(parent.named_children[0], source), ""
    call = parent.parent.parent if parent.parent.type == "argument_list" else None
    if call is not None and call.type == "call":
        return node_text(call.child_by_field_name("function"), source), "", ""
    return "", "", ""


def loop_end(node: Any) -> int:
    """The end of the outermost `for` or `while` statement a read at `node` runs in with
    the code of its def or lambda, or of the module; 0 outside one. When the loop runs
    again, a class or module binding later in it, which the read does not see by
    position, may answer it. A read in a function's body sees every binding anyway."""
    end, child = 0, node
    while (parent := child.parent) is not None:
        if parent.type in ("function_definition", "lambda") and _is(parent, "body", child):
            break
        if parent.type in _LOOPS:
            end = parent.end_byte
        child = parent
    return int(end)


def in_annotation(node: Any) -> bool:
    """Whether `node` stands in an annotation. Python evaluates one late or never
    (`from __future__ import annotations`, 3.14), so it may name a later binding."""
    while (node := node.parent) is not None and node.type not in SCOPE_KINDS:
        if node.type == "type":
            return True
        if node.type == "block":
            break
    return False


def scope_head(node: Any) -> Any:
    """The class or def whose name holds `node`, or the class whose bases hold it (`Sub`,
    `db` of `def db()`, or `Owner` of `class Sub(Mixin, Owner)`); None otherwise."""
    parent = node.parent
    if parent is not None and parent.type in _GENERIC and _is(parent, "name", node):
        return parent
    child = node
    while (parent := child.parent) is not None and parent.type not in SCOPE_KINDS:
        if parent.type == "block":
            return None
        child = parent
    holder = parent is not None and parent.type == "class_definition"
    return parent if holder and _is(parent, "superclasses", child) else None


def import_spec(node: Any, source: bytes) -> str:
    """For `X` in `from m import X as Y`: the module `m`; '' for a module path token."""
    aliased = node.parent.parent
    if aliased.type != "aliased_import" or aliased.parent.type != "import_from_statement":
        return ""
    return node_text(aliased.parent.child_by_field_name("module_name"), source)


# ---------------------------------------------------------------------------- bindings


def binding(node: Any, kind: VarKind, source: bytes) -> Binding:
    """What a binding token says about its variable."""
    if kind in ("import", "import_alias", "from_import"):
        module_spec, imported = _import_names(node, kind, source)
        return Binding(module_spec=module_spec, imported=imported)
    if kind == "assign" and node.parent.type == "assignment" and _is(node.parent, "left", node):
        right = node.parent.child_by_field_name("right")
        value_type = _annotation(node.parent.child_by_field_name("type"), source)
        return Binding(
            value_type=value_type or _value_type(right, source),
            dynamic_module=_callee(right, source) in DYNAMIC_IMPORTS,
        )
    if kind == "param" and node.parent.type in ("typed_parameter", "typed_default_parameter"):
        return Binding(value_type=_annotation(node.parent.child_by_field_name("type"), source))
    return Binding()


def bound_at(node: Any, kind: VarKind) -> int:
    """The byte from which a read in the same class or module body sees a binding: the
    end of the statement or expression that binds it, which runs its own reads first
    (`Foo = wrap(Foo)`, `class Foo(Foo)`, `for Foo in Foo`, `(Foo := Foo)`)."""
    if kind in ("def", "class", "walrus"):  # the name of a def, class or `:=`
        return int(node.parent.end_byte)
    if kind not in ("assign", "for", "with", "except"):
        return int(node.end_byte)
    child = node
    while (parent := child.parent).type in _PATTERNS:
        child = parent
    if parent.type in ("for_statement", "for_in_clause"):
        return int(parent.child_by_field_name("right").end_byte)
    # an assignment, or the target of a `with` item's or an `except` clause's `as`
    return int((parent.parent if parent.type == "as_pattern_target" else parent).end_byte)


def conditional(node: Any, kind: VarKind) -> bool:
    """Whether a binding token may leave its name unbound when the code of its scope runs:
    a `del`, an annotation without a value (`x: int`), or a binding in a branch, a loop,
    a `try`, a `with`, a `match` or a short-circuit expression of that code."""
    parent = node.parent
    if kind == "del" or (
        kind == "assign"
        and parent.type == "assignment"
        and _is(parent, "left", node)
        and parent.child_by_field_name("right") is None
    ):
        return True
    scope = enclosing(node)
    while parent is not None and parent != scope:
        if parent.type in _BRANCHES:
            return True
        parent = parent.parent
    return False


def _import_names(node: Any, kind: VarKind, source: bytes) -> tuple[str, str]:
    """(module_spec, imported) as `facts.Import` holds them."""
    if kind == "import":
        return node_text(node.parent, source), ""
    if kind == "from_import":
        stmt = node.parent.parent
        return node_text(stmt.child_by_field_name("module_name"), source), node_text(node, source)
    aliased = node.parent
    name = node_text(aliased.child_by_field_name("name"), source)
    if aliased.parent.type == "import_from_statement":
        return node_text(aliased.parent.child_by_field_name("module_name"), source), name
    return name, ""


def _callee(node: Any, source: bytes) -> str:
    if node is None or node.type != "call":
        return ""
    return node_text(node.child_by_field_name("function"), source)


def _value_type(right: Any, source: bytes) -> str:
    """What `x = <right>` makes `x`: the class a call of a dotted name makes (`C`,
    `mod.C`), a literal's type, or ''. Any other callee (`Owner().clone`, `a[0].make`)
    names no class."""
    if right is None:
        return ""
    if right.type == "call":
        return _dotted(right.child_by_field_name("function"), source)
    return _LITERAL_TYPES.get(right.type, "")


def _dotted(node: Any, source: bytes) -> str:
    """The text of an identifier or of a chain of attributes of one (`pkg.models.C`), as
    one dotted name; '' for any other expression."""
    if node.type not in ("identifier", "attribute"):
        return ""
    text = node_text(node, source)
    return text if DOTTED_NAME.fullmatch(text) else ""


def _annotation(node: Any, source: bytes) -> str:
    """The class an annotation names: `C`, `"C"`, `Optional[C]` or `C | None`."""
    if node is None:
        return ""
    if node.type == "type":
        return _annotation(node.named_children[0] if node.named_children else None, source)
    if node.type in ("identifier", "attribute"):
        return _dotted(node, source)
    if node.type == "string":
        content = _string_content(node, source)
        return content if DOTTED_NAME.fullmatch(content) else ""
    if node.type == "binary_operator":
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if right is not None and right.type == "none":
            return _annotation(left, source)
        return _annotation(right, source) if left is not None and left.type == "none" else ""
    head, arg = _generic_parts(node)
    if head is not None and node_text(head, source).rsplit(".", 1)[-1] == "Optional":
        return _annotation(arg, source)
    return ""


def _generic_parts(node: Any) -> tuple[Any, Any]:
    """(head, first argument) of `Optional[C]` as a generic type or a subscript."""
    if node.type == "generic_type" and node.named_child_count == 2:
        params = node.named_children[1].named_children
        return node.named_children[0], params[0] if params else None
    if node.type == "subscript":
        return node.child_by_field_name("value"), node.child_by_field_name("subscript")
    return None, None


def _fixture(fn: Any, source: bytes) -> Any:
    """The expression of the function's pytest fixture decorator, `pytest.fixture` or a
    call of it; None without one."""
    for d in _decorators(fn):
        expr = d.named_children[0] if d.named_children else None
        if expr is None:
            continue
        head = expr.child_by_field_name("function") if expr.type == "call" else expr
        if head is not None and node_text(head, source).endswith("fixture"):
            return expr
    return None


def _fixture_name(fn: Any, source: bytes) -> Any:
    """The node of the name a pytest fixture decorator's `name=` string gives the
    function's requests: the string's one part, which an interpolation or an empty string
    lacks; None without one."""
    call = _fixture(fn, source)
    if call is None or call.type != "call":
        return None
    for arg in call.child_by_field_name("arguments").named_children:
        value = arg.child_by_field_name("value")
        if arg.type == "keyword_argument" and value is not None and value.type == "string":
            if node_text(arg.child_by_field_name("name"), source) == "name":
                parts = value.named_children[1:-1]  # between its start and its end
                return parts[0] if [p.type for p in parts] == ["string_content"] else None
    return None


# ---------------------------------------------------------------------------- literals


def _string_content(string: Any, source: bytes) -> str:
    """The text between a string's quotes, interpolations included as written."""
    start, end = string.children[0], string.children[-1]
    return source[start.end_byte : end.start_byte].decode("utf-8", "replace")


def literal(node: Any, name: str, source: bytes, start: int) -> TextMatch:
    """What the match of `name` at byte `start`, which is no identifier token, is: inside
    a string, a comment, or other text. `spec` is the path before `.<name>` for a dotted
    string, the whole content for an annotation string, and the name the call's value is
    assigned to for the first argument of a call that makes a type."""
    if node.type == "comment":
        return TextMatch("comment")
    string = node
    while string is not None and string.type in _STRING_PARTS and string.type != "string":
        string = string.parent
    if string is None or string.type != "string":
        return TextMatch("text")
    content = _string_content(string, source)
    call_name = _lookup_callee(string, source) or _attribute_list(string, source)
    if _all_entry(string, source):
        return TextMatch("all_entry", call_name)
    if call_name.endswith("usefixtures"):
        return TextMatch("fixture_mark", call_name)
    if (made := _type_made(string, source)) is not None:
        return TextMatch("type_name", call_name, made)
    typed = in_annotation(string) or call_name.rsplit(".", 1)[-1] in _FORWARD_REFS
    if typed and not _type_value(string, source):
        return TextMatch("string_annotation", call_name, content)
    if content == name:
        return TextMatch("string_exact", call_name)
    dotted = re.fullmatch(r"[\w.]+", content) is not None
    if dotted and (prefix := _dotted_prefix(string, name, source, start)):
        return TextMatch("string_dotted", call_name, prefix)
    return TextMatch("string", call_name)


def _type_made(string: Any, source: bytes) -> str | None:
    """For the first argument of a call that makes a type (`_TYPE_MAKERS`), the name the
    call's value is assigned to: `Foo` of `Foo = namedtuple("Foo", ...)`, '' when it is
    no plain assignment's value. None for any other string."""
    args, call = string.parent, string.parent.parent
    if args.type != "argument_list" or call.type != "call":
        return None
    if next(c for c in args.named_children if c.type != "comment") != string:
        return None
    callee = _callee(call, source)
    if callee != "type" and callee.rpartition(".")[2] not in _TYPE_MAKERS:
        return None
    stmt = call.parent
    left = stmt.child_by_field_name("left") if stmt.type == "assignment" else None
    plain = left is not None and left.type == "identifier" and _is(stmt, "right", call)
    return node_text(left, source) if plain else ""


def _dotted_prefix(string: Any, name: str, source: bytes, start: int) -> str:
    """In a string that is a dotted path, the path before the match at `start` when the
    match is a whole segment after the first: `pkg.models` of `pkg.models.Foo`, and of
    `pkg.models.Foo.save`, the method a patch names; '' otherwise."""
    lo, hi = string.children[0].end_byte, string.children[-1].start_byte
    before, after = source[lo:start], source[start + len(name.encode()) : hi]
    if before[-1:] != b"." or after[:1] not in (b"", b"."):
        return ""
    return before[:-1].decode("utf-8", "replace")


def _type_value(string: Any, source: bytes) -> bool:
    """Whether a string in a type is a value: in `Literal[...]`, or in an argument of
    `Annotated[...]` after the first (`Literal["Dog"]` is a discriminator's value)."""
    arg, node = string, string.parent
    while node is not None and node.type not in SCOPE_KINDS and node.type != "block":
        head, first = _generic_parts(node)
        if head is not None and arg != head:
            generic = node_text(head, source).rsplit(".", 1)[-1]
            if generic == "Literal" or (generic == "Annotated" and arg != first):
                return True
        if node.type != "type_parameter":  # `generic_type` holds its arguments in one
            arg = node
        node = node.parent
    return False


def _lookup_callee(string: Any, source: bytes) -> str:
    """The callee of the closest call the string is an argument of, or the subscripted
    expression when the string is a subscript key (`globals()["X"]` -> `globals`)."""
    parent = string.parent
    if parent.type == "subscript" and _is(parent, "subscript", string):
        value = parent.child_by_field_name("value")
        return _callee(value, source) or node_text(value, source)
    node = string
    while (node := node.parent) is not None and node.type not in SCOPE_KINDS:
        if node.type == "call":
            return _callee(node, source)
        if node.type == "block":
            break
    return ""


def _attribute_list(string: Any, source: bytes) -> str:
    """The attribute of ATTRIBUTE_LISTS (`__slots__`) whose assignment in a class body
    lists `string`: as its whole value, an element of its list, tuple or set, or a key of
    its dict; '' otherwise."""
    value, parent = string, string.parent
    if parent.type in ("list", "tuple", "set"):
        value = parent
    elif parent.type == "pair" and _is(parent, "key", string):
        value = parent.parent
    stmt = value.parent
    if stmt is None or stmt.type != "assignment" or not _is(stmt, "right", value):
        return ""
    left = node_text(stmt.child_by_field_name("left"), source)
    holder = enclosing(stmt)
    in_class = holder is not None and holder.type == "class_definition"
    return left if in_class and left in ATTRIBUTE_LISTS else ""


def _all_entry(string: Any, source: bytes) -> bool:
    """A name a module-level statement exports: in the value of `__all__ = ...` or
    `__all__ += ...`, or in an argument of `__all__.extend`, `.append` or `.insert`,
    through lists, tuples, sets, `+`, conditional expressions and parentheses."""
    node, holder = string, string.parent
    while holder.type in _ALL_PARTS:
        node, holder = holder, holder.parent
    if holder.type in ("assignment", "augmented_assignment"):
        left = holder.child_by_field_name("left")
        named = left is not None and node_text(left, source) == "__all__"
        exported = named and _is(holder, "right", node)
    elif holder.type == "argument_list":
        exported = _callee(holder.parent, source) in _ALL_METHODS
    else:
        return False
    return exported and enclosing(holder) is None


def star_imports(root: Any, source: bytes) -> tuple[str, ...]:
    """The module, as written, of each module-level `from m import *` statement."""
    if not _STAR.search(source):
        return ()
    out: list[str] = []
    todo = list(reversed(root.named_children))
    while todo:
        node = todo.pop()
        if node.type == "import_from_statement" and any(
            c.type == "wildcard_import" for c in node.named_children
        ):
            out.append(node_text(node.child_by_field_name("module_name"), source))
        elif node.type in _COMPOUND:
            todo.extend(reversed(node.named_children))
    return tuple(out)


def module_specs(source: bytes) -> tuple[str, ...]:
    """No specifiers: Python's import ladder resolves a module against the includes on
    its own, and no other import of the file explains an include away (`modules._python`)."""
    return ()


# ---------------------------------------------------------------------------- resolve


def resolve(
    name: str,
    chain: Sequence[Scope],
    find: Callable[[int, str, int], int],
    redirected: Callable[[int, str], str],
    at: int,
) -> int:
    """The variable `name` read at byte `at` resolves to, -1 when free (a builtin, an
    injected or an undefined name). `chain` holds the scopes the read sees, from the
    lookup scope to the module (`facts.lookup_chain`); `find(scope, name, before)` is
    the variable bound in `scope`, with a binding in effect at byte `before` unless it
    is -1. A read through class bodies, annotation scopes and list, set or dict
    comprehensions only runs with its statement, so a class or module body it reaches
    sees just the bindings of the statements before it (LOAD_NAME); a read through a
    function, a lambda or a generator expression sees any (LOAD_GLOBAL at call time,
    closures)."""
    eager = True  # the read runs with its statement
    for s in chain:
        eager = eager and s.kind in _EAGER
        before = at if eager and s.kind in ("class", "module") else -1
        how = redirected(s.id, name)
        if how == "global":
            return find(0, name, before)
        if how == "nonlocal":
            continue
        var = find(s.id, name, before)
        if var >= 0:
            return var
    return -1
