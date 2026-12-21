"""The statements a documentation page gives an operator, read from the page itself, so
the statement a test runs is the one the page holds."""

from __future__ import annotations

import re
import textwrap
from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs"
# A list item indents its block: the closing fence keeps the opening one's indent.
_SQL_BLOCK = re.compile(r"^( *)```sql\n(.*?)^\1```$", re.DOTALL | re.MULTILINE)


def statements(page: str, heading: str, level: int = 2) -> list[str]:
    """The fenced `sql` blocks under the `heading` of `docs/<page>` at `level`, in page
    order, up to the next heading of that level or above."""
    text = (DOCS / page).read_text(encoding="utf-8")
    marker = f"\n{'#' * level} {heading}\n"
    start = text.index(marker) + len(marker)
    end = re.compile(rf"^#{{2,{level}}} ", re.MULTILINE).search(text, start)
    section = text[start : end.start() if end else len(text)]
    return [textwrap.dedent(block).strip() for _, block in _SQL_BLOCK.findall(section)]


def read_only_statements(page: str, heading: str) -> list[str]:
    """The `statements` under the level-2 `heading`. Each must be a single SELECT."""
    found = statements(page, heading)
    for statement in found:
        assert statement.startswith("SELECT"), statement
        assert ";" not in statement.rstrip(";"), statement
    return found
