"""Every node type and field name the rename plan's rules read exists in the loaded
grammars, Python's in python and TypeScript's and JavaScript's in typescript, tsx and
javascript, and the rules read none outside the lists: a grammar upgrade that renames a
node fails here instead of silently dropping sites."""

from __future__ import annotations

import ast
import inspect
from types import ModuleType

import pytest

from server.code.domain.rename import js_scopes, py_scopes

tree_sitter = pytest.importorskip("tree_sitter")
tree_sitter_python = pytest.importorskip("tree_sitter_python")
tree_sitter_typescript = pytest.importorskip("tree_sitter_typescript")
tree_sitter_javascript = pytest.importorskip("tree_sitter_javascript")

LANGUAGE = tree_sitter.Language(tree_sitter_python.language())
SCRIPTS = {
    "typescript": tree_sitter.Language(tree_sitter_typescript.language_typescript()),
    "tsx": tree_sitter.Language(tree_sitter_typescript.language_tsx()),
    "javascript": tree_sitter.Language(tree_sitter_javascript.language()),
}


def _strings(nodes: list[ast.expr]) -> set[str]:
    return {n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def _typed_names(tree: ast.AST) -> set[str]:
    """Names bound to a node's type: `t = parent.type`, `t, pt = node.type, parent.type`."""
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            pairs = (
                zip(target.elts, node.value.elts, strict=False)
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple)
                else [(target, node.value)]
            )
            out |= {
                t.id
                for t, v in pairs
                if isinstance(t, ast.Name) and getattr(v, "attr", "") == "type"
            }
    return out


def _literals_read(source: str) -> tuple[set[str], set[str]]:
    """(node types, field names) code spells: compared with a node's `.type`, directly or
    through a name bound to it, or a key of a dict literal looked up by one; or passed
    to `child_by_field_name`, `_is`, or `_field_role` (a rule that calls `_is` with it)."""
    tree = ast.parse(source)
    typed = _typed_names(tree)

    def is_type(node: ast.expr) -> bool:
        return getattr(node, "attr", "") == "type" or getattr(node, "id", "") in typed

    types: set[str] = set()
    fields: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Call(func=ast.Attribute(attr="child_by_field_name"), args=args):
                fields |= _strings(args)
            case ast.Call(func=ast.Name(id="_is"), args=[_, field, *_]):
                fields |= _strings([field])
            case ast.Call(func=ast.Name(id="_field_role"), args=[field, *_]):
                fields |= _strings([field])
            case ast.Compare(left=left, comparators=rights) if is_type(left):
                for right in rights:
                    types |= _strings(
                        right.elts if isinstance(right, ast.Tuple | ast.Set) else [right]
                    )
            case ast.Call(
                func=ast.Attribute(value=ast.Dict(keys=keys), attr="get"), args=[key, *_]
            ) if is_type(key):
                types |= _strings([k for k in keys if k is not None])
    return types, fields


def test_the_scan_reads_every_form_a_node_type_is_read_in() -> None:
    source = """
x = node.child_by_field_name("f1")
_is(parent, "f2", child)
_field_role("f3", "member")
if node.type == "a" or node.type in ("b", "c"): pass
t = parent.type
if t == "d" or t not in {"e"}: pass
{"g": 1}.get(t, 0)
{"h": 1}.get(node.type)
u, pt = node.type, parent.type
if pt == "i" or u == "j": pass
other == "no"
"""
    assert _literals_read(source) == (set("abcdeghij"), {"f1", "f2", "f3"})


def test_every_listed_node_type_and_field_exists_in_the_python_grammar() -> None:
    missing = sorted(t for t in py_scopes.NODE_TYPES if LANGUAGE.id_for_node_kind(t, True) is None)
    assert missing == []
    assert sorted(f for f in py_scopes.FIELDS if LANGUAGE.field_id_for_name(f) is None) == []


@pytest.mark.parametrize(
    ("grammar", "absent", "absent_fields"),
    [
        ("typescript", js_scopes.JS_ONLY | js_scopes.JSX_ONLY, frozenset()),
        ("tsx", js_scopes.JS_ONLY, frozenset()),
        ("javascript", js_scopes.TS_ONLY, js_scopes.TS_ONLY_FIELDS),
    ],
)
def test_every_listed_node_type_and_field_exists_in_the_script_grammars(
    grammar: str, absent: frozenset[str], absent_fields: frozenset[str]
) -> None:
    """Each grammar holds every type and field but those it is listed as lacking, and
    lacks each of those: a grammar that gains one has its list shrink."""
    language = SCRIPTS[grammar]
    missing = {t for t in js_scopes.NODE_TYPES if language.id_for_node_kind(t, True) is None}
    assert missing == absent
    assert {t for t in js_scopes.TOKENS if language.id_for_node_kind(t, False) is None} == set()
    assert {f for f in js_scopes.FIELDS if language.field_id_for_name(f) is None} == absent_fields


@pytest.mark.parametrize(
    ("module", "listed"),
    [(py_scopes, py_scopes.NODE_TYPES), (js_scopes, js_scopes.NODE_TYPES | js_scopes.TOKENS)],
)
def test_the_rules_read_only_listed_node_types_and_fields(
    module: ModuleType, listed: frozenset[str]
) -> None:
    types, fields = _literals_read(inspect.getsource(module))
    assert types and fields
    assert types - listed == set()
    assert fields - module.FIELDS == set()


def test_the_role_rules_are_keyed_by_listed_node_types() -> None:
    assert set(py_scopes._ROLE_RULES) <= py_scopes.NODE_TYPES
    rules = {*js_scopes._IDENT_RULES, *js_scopes._DECL_NAMES, *js_scopes._MEMBER_NAMES}
    assert rules <= js_scopes.NODE_TYPES
