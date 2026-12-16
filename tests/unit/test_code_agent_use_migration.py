"""The agent-use migrations on clickhouse-local, each found by its suffix.

The code trace identity migration (`*_code_trace_identity.sql`) turns the tables a build
before it created into the ones schemas/schema.sql declares, a second run changes
nothing, and a row such a build inserts, naming only the columns it knows, reads as
unattributed and owned by no one, whether it was written before the migration or after
it. The code hook events migration (`*_code_hook_events.sql`) creates the table
schemas/schema.sql declares, and a re-posted event is stored once: insert dedup drops a
batch sent again under its token, and a copy that slipped past it reads as one row under
FINAL, in the same monthly partition."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from tests.unit.clickhouse_local import CLICKHOUSE, ROOT, ddl, migration, run

pytestmark = pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")

IDENTITY = next((ROOT / "schemas" / "migrations").glob("*_code_trace_identity.sql")).name
HOOK_EVENTS = next((ROOT / "schemas" / "migrations").glob("*_code_hook_events.sql")).name
_TABLE = re.compile(r"ALTER TABLE loom\.(\w+)")
_ADDED = re.compile(r"ADD (?:COLUMN|INDEX) IF NOT EXISTS `?(\w+)`?")
_DECLARED = re.compile(r"^\s+(?:INDEX )?`?(\w+)`? ")

# A row as a build before the migration inserts it: its own columns, named.
_OLD_ROWS = {
    "code_search_trace": "(org, namespace, op, query) VALUES ('o', 'n', 'code.search', '{tag}')",
    "code_search_outcome": "(org, namespace, trace_run_id, action) VALUES ('o', 'n', '{tag}', 1)",
}


def _added() -> dict[str, set[str]]:
    """The columns and indexes the migration adds, per table."""
    added: dict[str, set[str]] = {}
    for statement in migration(IDENTITY):
        added.setdefault(_TABLE.findall(statement)[0], set()).update(_ADDED.findall(statement))
    return added


def _before(table: str) -> str:
    """The table as a build before the migration created it: schema.sql's DDL without the
    columns and indexes the migration adds."""
    added = _added()[table]
    lines = [
        line
        for line in ddl(table).splitlines()
        if not ((m := _DECLARED.match(line)) and m[1] in added)
    ]
    close = lines.index(")")
    lines[close - 1] = lines[close - 1].rstrip(",")
    return "\n".join(lines)


def _insert(table: str, tag: str) -> str:
    return f"INSERT INTO loom.{table} " + _OLD_ROWS[table].format(tag=tag)


def _migrated() -> list[str]:
    """The old tables with a row in each, the migration twice (a boot that runs it again
    changes nothing), a row the old build inserts afterwards, and schema.sql's tables
    beside them in `dump`."""
    return [
        *map(_before, _OLD_ROWS),
        *(_insert(table, "before") for table in _OLD_ROWS),
        *migration(IDENTITY),
        *migration(IDENTITY),
        *(_insert(table, "after") for table in _OLD_ROWS),
        "CREATE DATABASE dump",
        *(ddl(table).replace("CREATE TABLE loom.", "CREATE TABLE dump.", 1) for table in _OLD_ROWS),
    ]


def test_the_migration_is_found_by_its_suffix_and_alters_both_tables() -> None:
    assert IDENTITY.endswith("_code_trace_identity.sql")
    assert _added() == {
        "code_search_trace": {
            "session_id",
            "client",
            "actor",
            "origin",
            "session_bloom_idx",
            "actor_bloom_idx",
        },
        "code_search_outcome": {"agent", "user_id", "session_id", "client", "actor"},
    }


@pytest.mark.parametrize("table", sorted(_OLD_ROWS))
def test_the_migrated_table_is_the_one_schema_sql_declares(table: str) -> None:
    shape = run(
        _migrated(),
        "SELECT database, groupArray((name, type, default_kind, default_expression)) AS cols "
        "FROM (SELECT * FROM system.columns WHERE table = {t:String} ORDER BY position) "
        "GROUP BY database ORDER BY database",
        {"t": table},
    )
    columns = {r["database"]: r["cols"] for r in shape}
    assert columns["loom"] == columns["dump"]
    indexes = run(
        _migrated(),
        "SELECT database, groupArray((name, type_full, expr, granularity)) AS idx "
        "FROM (SELECT * FROM system.data_skipping_indices WHERE table = {t:String} "
        "ORDER BY name) GROUP BY database ORDER BY database",
        {"t": table},
    )
    by_database = {r["database"]: r["idx"] for r in indexes}
    assert by_database.get("loom") == by_database.get("dump")


def test_an_old_build_s_trace_rows_read_as_unattributed() -> None:
    got = run(
        _migrated(),
        "SELECT query, session_id, client, actor, origin FROM loom.code_search_trace "
        "ORDER BY query",
    )
    assert got == [
        {"query": tag, "session_id": "-", "client": "", "actor": "", "origin": ""}
        for tag in ("after", "before")
    ]


def test_an_old_build_s_outcome_rows_take_the_identity_defaults() -> None:
    got = run(
        _migrated(),
        "SELECT trace_run_id, agent, user_id, session_id, client, actor "
        "FROM loom.code_search_outcome ORDER BY trace_run_id",
    )
    assert got == [
        {
            "trace_run_id": tag,
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "client": "",
            "actor": "",
        }
        for tag in ("after", "before")
    ]


# ---- code hook events

# An event a day old, well inside the table's TTL, at millisecond precision.
_TS = (datetime.now(UTC) - timedelta(days=1)).replace(microsecond=123_000)


def _event_insert(ingested_at: str, token: str = "") -> str:
    """One event row, as `code.hook_events` writes it, at `{ts}` (the DDL fills
    `ingested_at`; set here so two copies differ in nothing else), under `token` when
    given."""
    settings = f" SETTINGS insert_deduplication_token = '{token}'" if token else ""
    return (
        "INSERT INTO loom.code_hook_events (ts, ingested_at, org, namespace, session_id, "
        "client, actor, event_id, tool, path, decision, reason) "
        f"{settings} VALUES ({{ts:DateTime64(3)}}, {ingested_at}, 'o', 'n', 'sess-1', "
        "'codex', 'human:kim', '0000000000000000000a', 'Read', 'src/a.py', 'ran_locally', "
        "'under_max_lines')"
    )


def test_the_hook_events_migration_creates_the_table_schema_sql_declares() -> None:
    assert HOOK_EVENTS.endswith("_code_hook_events.sql")
    setup = [
        *migration(HOOK_EVENTS),
        *migration(HOOK_EVENTS),
        "CREATE DATABASE dump",
        ddl("code_hook_events").replace("CREATE TABLE loom.", "CREATE TABLE dump.", 1),
    ]
    shape = run(
        setup,
        "SELECT database, engine_full FROM system.tables WHERE name = 'code_hook_events' "
        "ORDER BY database",
    )
    assert shape[0]["engine_full"] == shape[1]["engine_full"]
    cols = run(
        setup,
        "SELECT database, groupArray((name, type, default_kind, default_expression)) AS cols "
        "FROM (SELECT * FROM system.columns WHERE table = 'code_hook_events' ORDER BY position) "
        "GROUP BY database ORDER BY database",
    )
    assert cols[0]["cols"] == cols[1]["cols"]


def test_a_batch_posted_again_under_its_token_is_dropped() -> None:
    setup = [
        *migration(HOOK_EVENTS),
        _event_insert("now() - 5", token="hook:batch"),
        _event_insert("now()", token="hook:batch"),
    ]
    rows = run(setup, "SELECT count() AS n FROM loom.code_hook_events", {"ts": _TS})
    assert rows == [{"n": 1}]


def test_a_copy_past_insert_dedup_reads_as_one_row_under_final_in_one_partition() -> None:
    setup = [*migration(HOOK_EVENTS), _event_insert("now() - 5"), _event_insert("now()")]
    stored = run(
        setup,
        "SELECT count() AS n, uniqExact(_partition_id) AS parts FROM loom.code_hook_events",
        {"ts": _TS},
    )
    assert stored == [{"n": 2, "parts": 1}]
    final = run(
        setup,
        "SELECT event_id, toUnixTimestamp64Milli(ts) AS ts_ms, toString(decision) AS d "
        "FROM loom.code_hook_events FINAL",
        {"ts": _TS},
    )
    assert final == [
        {
            "event_id": "0000000000000000000a",
            "ts_ms": int(_TS.timestamp() * 1000),
            "d": "ran_locally",
        }
    ]
