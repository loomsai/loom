"""The migration that creates loom.legal_holds is the number the placement and fleet
gates wait for: renumbering the file moves the constant with it. Every writer of the
table sends every column (`tests/unit/test_rmt_write_paths.py`)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from server.knowledge.domain.legal_holds import LEGAL_HOLDS_MIGRATION
from tests.unit.schema_ddl import column_names

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


def test_the_constant_names_the_file_that_creates_the_table() -> None:
    (path,) = MIGRATIONS.glob("*_legal_holds.sql")
    assert int(path.name.split("_", 1)[0]) == LEGAL_HOLDS_MIGRATION
    text = path.read_text()
    assert "CREATE TABLE IF NOT EXISTS loom.legal_holds" in text
    assert "ENGINE = ReplacingMergeTree(version)" in text
    assert "ORDER BY (org, namespace, hold_no)" in text


def test_no_other_file_takes_the_number() -> None:
    taken = [p.name for p in MIGRATIONS.glob(f"{LEGAL_HOLDS_MIGRATION:03d}_*.sql")]
    assert taken == [f"{LEGAL_HOLDS_MIGRATION:03d}_legal_holds.sql"]


def test_a_version_row_carries_every_column() -> None:
    """Under FINAL the newest version is served whole: a row without a column would land
    its default over the value the hold kept."""
    from server.knowledge.app.legal_holds import hold_row
    from server.knowledge.domain.legal_holds import Hold

    t = datetime(2026, 12, 3, 9, 30)
    hold = Hold(
        "acme", "legal", 7, "active", "Matter", (), "human:a", t, "human:a", t, "", None, None, 1
    )
    assert sorted(hold_row(hold)) == sorted(column_names("legal_holds"))
