"""The suggestion tables' fleet gate is the migration that creates them and the namespace
switch: renumbering the file moves the constant with it. The jobs table's TTL is `JOB_KEEP`,
which bounds the stale sweep's read."""

from __future__ import annotations

from server.core.paths import MIGRATIONS_DIR
from server.memory.domain.link_suggestions import JOB_KEEP, MIGRATION


def test_the_gate_names_the_migration_that_made_the_table() -> None:
    made = [
        p.name
        for p in MIGRATIONS_DIR.glob("*.sql")
        if "CREATE TABLE IF NOT EXISTS loom.memory_suggestions\n" in p.read_text()
    ]
    assert made == [f"{MIGRATION:03d}_memory_suggestions.sql"]
    text = (MIGRATIONS_DIR / made[0]).read_text()
    for table in ("memory_suggestion_jobs", "memory_suggestion_rejections"):
        assert f"CREATE TABLE IF NOT EXISTS loom.{table}\n" in text
    assert "ADD COLUMN IF NOT EXISTS `link_suggestions` Nullable(Bool)" in text


def test_no_other_file_takes_the_number() -> None:
    taken = [p.name for p in MIGRATIONS_DIR.glob(f"{MIGRATION:03d}_*.sql")]
    assert taken == [f"{MIGRATION:03d}_memory_suggestions.sql"]


def test_the_jobs_table_keeps_a_job_as_long_as_the_stale_sweep_reads() -> None:
    text = (MIGRATIONS_DIR / f"{MIGRATION:03d}_memory_suggestions.sql").read_text()
    assert f"TTL toDateTime(enqueued_at) + toIntervalDay({JOB_KEEP.days})\n" in text
