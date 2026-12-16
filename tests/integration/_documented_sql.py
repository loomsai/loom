"""The statements a documentation page gives an operator, read from the page itself, so
the statement a test runs is the one the page holds."""

from __future__ import annotations

import re
from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs"
_SQL_BLOCK = re.compile(r"^```sql\n(.*?)^```$", re.DOTALL | re.MULTILINE)


def read_only_statements(page: str, heading: str) -> list[str]:
    """The fenced `sql` blocks under the level-2 `heading` of `docs/<page>`, in page
    order, up to the next level-2 heading. Each must be a single SELECT."""
    text = (DOCS / page).read_text(encoding="utf-8")
    start = text.index(f"\n## {heading}\n")
    end = text.find("\n## ", start + 1)
    section = text[start : end if end != -1 else len(text)]
    statements = [block.strip() for block in _SQL_BLOCK.findall(section)]
    for statement in statements:
        assert statement.startswith("SELECT"), statement
        assert ";" not in statement.rstrip(";"), statement
    return statements
