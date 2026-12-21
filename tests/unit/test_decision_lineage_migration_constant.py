"""The decision lineage gate names the migration that adds `loom.decision_proposals`.

A writer of the lineage edge columns, the proposals, the decision record's people and
version keys or the people tags waits until every live replica runs that migration, since
a build that runs it reads and carries them. This test fails when the gate's number differs
from the migration file's, so a renumbered file cannot open the gate early.
"""

from __future__ import annotations

from server.core.paths import MIGRATIONS_DIR
from server.memory.domain.decision_schema import DECISION_LINEAGE_MIGRATION


def test_the_gate_names_the_migration_that_adds_the_proposals() -> None:
    made = [
        path.name
        for path in MIGRATIONS_DIR.glob("*.sql")
        if "CREATE TABLE IF NOT EXISTS loom.decision_proposals" in path.read_text(encoding="utf-8")
    ]
    assert made == [f"{DECISION_LINEAGE_MIGRATION:03d}_decision_lineage.sql"]
