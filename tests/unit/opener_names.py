"""The names of the standard library that open a request, and where a module uses
them: what the scans of the client commands and of the server's senders share."""

from __future__ import annotations

import ast

OPENERS = frozenset(
    {
        "urlopen",
        "urlretrieve",
        "build_opener",
        "OpenerDirector",
        "install_opener",
        "HTTPConnection",
        "HTTPSConnection",
    }
)


def opener_names(tree: ast.Module) -> list[str]:
    """Each use in `tree` of a name in `OPENERS`, sorted: as a name, an attribute, an
    imported name or a text that holds the name alone. One that is called ends in
    `()`."""
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, ast.alias):
            name = node.name.rpartition(".")[2]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            name = node.value
        else:
            continue
        if name in OPENERS:
            found.append(f"{name}()" if id(node) in called else name)
    return sorted(found)
