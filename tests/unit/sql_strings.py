"""The string literals of a Python module, read as the SQL they would send.

Every string constant and f-string of the module's code, docstrings left out, each with
the innermost function that holds it. An f-string reads as one text with each
replacement field written `{expression}`, so `f"UPDATE {table} SET"` keeps its shape.
A comment is not a string node, so it is never read.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

_SCOPES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True)
class Literal:
    function: str  # the innermost enclosing function; "" outside any
    line: int
    text: str


def _docstrings(tree: ast.Module) -> set[int]:
    """The ids of the docstring nodes of the module, its classes and its functions."""
    return {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, _SCOPES)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }


def joined(node: ast.JoinedStr) -> str:
    """An f-string as its SQL reads: each replacement field as `{expression}`."""
    return "".join(
        "{" + ast.unparse(part.value) + "}"
        if isinstance(part, ast.FormattedValue)
        else str(getattr(part, "value", ""))
        for part in node.values
    )


def literals(tree: ast.Module) -> list[Literal]:
    """Every string of the module's code in source order, docstrings left out."""
    skipped = _docstrings(tree)
    found: list[Literal] = []

    def visit(node: ast.AST, function: str) -> None:
        if id(node) in skipped:
            return
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.JoinedStr):
            found.append(Literal(function, node.lineno, joined(node)))
            return  # its parts are read joined, never again on their own
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append(Literal(function, node.lineno, node.value))
            return
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "")
    return found
