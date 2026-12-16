"""The history of shared copies holds every column of `loom.shared`, and its view
copies every one of them."""

from __future__ import annotations

import re

from server.core.paths import REPO_ROOT

_SCHEMA = (REPO_ROOT / "schemas" / "schema.sql").read_text()
_COLUMN = re.compile(r"^\s+`(\w+)` (.+?),?$", re.M)


def _table(name: str) -> tuple[list[tuple[str, str]], str]:
    """The columns of `loom.<name>` with their types, and the rest of its statement."""
    body = _SCHEMA.split(f"CREATE TABLE IF NOT EXISTS loom.{name}\n(", 1)[1].split(";", 1)[0]
    columns, _, rest = body.partition("\n)\n")
    return _COLUMN.findall(columns), rest


def test_view_columns_match_table() -> None:
    """Fails when a column is added to `loom.shared` and not to its history, or to the
    history and not to the view: a read at a past time would then serve a row without
    it."""
    shared, _ = _table("shared")
    history, rest = _table("shared_versions")
    assert history == shared
    view = _SCHEMA.split(
        "CREATE MATERIALIZED VIEW IF NOT EXISTS loom.shared_versions_mv TO loom.shared_versions\n",
        1,
    )[1].split(";", 1)[0]
    selected = re.findall(r"^\s+(\w+),?$", view, flags=re.M)
    assert selected == [name for name, _ in shared]
    assert view.rstrip().endswith("FROM loom.shared")
    # One row a (key, version): an insert sent twice collapses.
    assert "ReplacingMergeTree" in rest
    assert "ORDER BY (org, namespace, memory_key, version)" in rest
