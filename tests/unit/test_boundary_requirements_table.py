"""The boundary page's table of requirements names tests that exist."""

from __future__ import annotations

import ast
import re

from server.core.paths import REPO_ROOT

PAGE = REPO_ROOT / "docs" / "architecture" / "mcp-source-worker-boundary.md"
_HEADING = "## Requirements and their tests"
_NAMED = re.compile(r"`(tests/[\w/]+\.py)::(\w+)`")


def _rows() -> list[str]:
    """The data rows of the section's table, past the header and its rule."""
    section = PAGE.read_text(encoding="utf-8").split(_HEADING, 1)[1].split("\n## ", 1)[0]
    return [line for line in section.splitlines() if line.startswith("|")][2:]


def test_every_test_the_table_names_exists() -> None:
    """Fails when a row names a test that was renamed or removed, or names none."""
    rows = _rows()
    assert rows and all(_NAMED.search(row) for row in rows), "a row names no test"
    named = [found for row in rows for found in _NAMED.findall(row)]
    missing = []
    for path, name in named:
        file = REPO_ROOT / path
        defined = (
            {
                node.name
                for node in ast.walk(ast.parse(file.read_text(encoding="utf-8")))
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            }
            if file.is_file()
            else set()
        )
        if name not in defined:
            missing.append(f"{path}::{name}")
    assert not missing, f"the boundary page names tests that do not exist: {missing}"
