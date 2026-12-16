"""The kinds gate names the migration that adds `operator_edges.declared_at`.

A reserved kind tag is written only once every live replica runs that migration, since a
build that runs it carries those tags through every write. This test fails when the gate's
number differs from the migration file's, so a renumbered file cannot open the gate early.
"""

from __future__ import annotations

from server.core.paths import MIGRATIONS_DIR
from server.memory.domain.record_kinds import KINDS_MIGRATION


def test_the_gate_names_the_migration_that_adds_declared_at() -> None:
    made = [
        path.name
        for path in MIGRATIONS_DIR.glob("*.sql")
        if "ADD COLUMN IF NOT EXISTS `declared_at`" in path.read_text(encoding="utf-8")
    ]
    assert made == [f"{KINDS_MIGRATION:03d}_operator_edges_declared_at.sql"]
