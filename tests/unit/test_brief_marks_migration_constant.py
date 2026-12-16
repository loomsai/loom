"""The fleet gate of session.brief_close names the migration that made
`loom.session_brief_marks`.

A close is refused while a replica runs a build below that migration: such a build has no
erasure step for a mark. This test fails when the gate's number differs from the migration
file's, so a renumbered file cannot open the gate early.
"""

from __future__ import annotations

from server.core.paths import MIGRATIONS_DIR
from server.memory.domain.session_brief import BRIEF_MARKS_MIGRATION


def test_the_gate_names_the_migration_that_made_the_table() -> None:
    made = [
        path.name
        for path in MIGRATIONS_DIR.glob("*.sql")
        if "CREATE TABLE IF NOT EXISTS loom.session_brief_marks\n"
        in path.read_text(encoding="utf-8")
    ]
    assert made == [f"{BRIEF_MARKS_MIGRATION:03d}_session_brief_workstreams.sql"]
