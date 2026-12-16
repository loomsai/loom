"""The expiry sweep's candidate read against a live ClickHouse: the heads that are due
come back oldest first and nothing else takes a slot of the batch, the read leaves the
stored values of the rest of the table alone on a table that carries a patch part, and
a backlog of due rows is read without handing its keys to the primary index.

Each case copies loom.memory and loom.namespaces into a database of its own
(`LOOM_CH_DATABASE`), so the server's workers never see its rows. Skips cleanly when
LOOM_CH_HOST is unset."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.memory.store.sweeps import _INDEX_SET_MAX_KEYS

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)

ROOT = Path(__file__).resolve().parents[2]
ORG = "itest-expiry-read"

# find_expired_candidates in a process whose settings name the copy's database; its
# statements carry argv[1] in log_comment.
_FIND = """
import asyncio, json, sys
from server.core.ch import get_client, set_query_tag
from server.memory.store.sweeps import find_expired_candidates

async def main():
    ch = get_client()
    await ch.connect()
    set_query_tag(sys.argv[1])
    rows = await find_expired_candidates(batch_size=int(sys.argv[2]), refused=(), ch=ch)
    print(json.dumps([r.memory_key for r in rows]))

asyncio.run(main())
"""


@pytest.fixture
def copy(ch_client: Any) -> Iterator[tuple[str, dict[str, str]]]:
    """(database, env naming it): empty copies of loom.memory and loom.namespaces with
    merges stopped, so every version a case writes stays a physical row. The database
    is dropped when the test ends."""
    db = f"loomitest_expiry_{uuid.uuid4().hex[:8]}"
    ch_client.command(f"CREATE DATABASE {db}")
    try:
        ch_client.command(f"CREATE TABLE {db}.memory AS loom.memory")
        ch_client.command(f"CREATE TABLE {db}.namespaces AS loom.namespaces")
        ch_client.command(f"SYSTEM STOP MERGES {db}.memory")
        env = {
            **os.environ,
            "PYTHONPATH": str(ROOT),
            "LOOM_ENV_FILE": "",
            "LOOM_CH_DATABASE": db,
            "LOOM_CH_TELEMETRY_DATABASE": f"{db}_telemetry",
        }
        yield db, env
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {db} SYNC")


def _write(
    ch: Any,
    db: str,
    key: str,
    *,
    version: int = 1,
    expired_hours_ago: int | None = None,
    expires_in_hours: int | None = None,
    tombstoned: bool = False,
    namespace: str = "ns",
    lock_mode: str = "",
) -> None:
    """One version row of `key`, in a part of its own."""
    if expired_hours_ago is not None:
        expires_at = f"now() - INTERVAL {expired_hours_ago} HOUR"
    elif expires_in_hours is not None:
        expires_at = f"now() + INTERVAL {expires_in_hours} HOUR"
    else:
        expires_at = "NULL"
    ch.command(
        f"INSERT INTO {db}.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, expires_at, tombstoned_at, lock_mode) "
        f"SELECT '{ORG}', '{namespace}', 'agent', '-', '-', '{key}', 'semantic', 'v', "
        f"{version}, {expires_at}, {'now()' if tombstoned else 'NULL'}, '{lock_mode}'"
    )


def _fill(
    ch: Any, db: str, rows: int, value_bytes: int, parts: int = 4, key_bytes: int = 8
) -> None:
    """`rows` live memories that never expire, each value `value_bytes` long, under
    keys of `key_bytes` that sort before every key a case writes. They go in as `parts`
    parts whose key ranges interleave, as the parts of a table that takes writes do:
    FINAL has to merge them, where it reads a part no other part overlaps as it is."""
    for part in range(parts):
        ch.command(
            f"INSERT INTO {db}.memory (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_type, value, version) "
            f"SELECT '{ORG}', 'ns', 'agent', '-', '-', "
            f"concat('a', leftPad(toString(number), 7, '0'), repeat('k', {key_bytes - 8})), "
            f"'semantic', repeat('v', {value_bytes}), 1 FROM numbers({rows}) "
            f"WHERE number % {parts} = {part}"
        )


def _leave_a_patch_part(ch: Any, db: str, *, required: bool = True) -> None:
    """One lightweight UPDATE on the copy, as a retention restamp writes on loom.memory.
    While the table carries its patch part ClickHouse does not defer a column, so a
    FINAL statement reads every column it selects before its WHERE. Where the server
    has lightweight updates off, a case that is about the patch part skips and one
    that only reads under it (`required` false) goes on without."""
    on = ch.query(
        "SELECT value FROM system.settings WHERE name = 'enable_lightweight_update'"
    ).result_rows
    if not on or str(on[0][0]) != "1":
        if required:
            pytest.skip("this ClickHouse has lightweight updates off: no patch part to read under")
        return
    ch.command(
        f"UPDATE {db}.memory SET retention_days = 1 WHERE startsWith(memory_key, 'a0000000')"
    )
    patches = ch.query(
        "SELECT count() FROM system.parts WHERE database = {d:String} AND table = 'memory' "
        "AND active AND startsWith(name, 'patch')",
        parameters={"d": db},
    ).result_rows
    assert int(patches[0][0]) > 0


def _find(env: dict[str, str], tag: str, batch_size: int) -> list[str]:
    r = subprocess.run(
        [sys.executable, "-c", _FIND, tag, str(batch_size)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    return list(json.loads(r.stdout.strip().splitlines()[-1]))


def _stored_bytes(ch: Any, db: str, column: str) -> int:
    """The uncompressed bytes the memory table holds of `column`."""
    return int(
        ch.query(
            "SELECT sum(column_data_uncompressed_bytes) FROM system.parts_columns "
            "WHERE database = {d:String} AND table = 'memory' AND column = {c:String} AND active",
            parameters={"d": db, "c": column},
        ).result_rows[0][0]
    )


def _batch_statement(ch: Any, tag: str) -> tuple[int, int]:
    """What the batch statement sent under `tag` cost, from its row of system.query_log:
    `read_bytes` and `memory_usage`."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    rows = ch.query(
        "SELECT read_bytes, memory_usage FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {t:String}) AND query LIKE '%ORDER BY expires_at ASC%'",
        parameters={"t": tag},
    ).result_rows
    assert len(rows) == 1, rows
    return int(rows[0][0]), int(rows[0][1])


def test_due_heads_come_back_oldest_first_and_nothing_else_takes_a_slot(
    ch_client: Any, copy: tuple[str, dict[str, str]]
) -> None:
    db, env = copy
    _fill(ch_client, db, rows=1_000, value_bytes=10)
    # Five due heads; "due-0" expired first.
    for n in range(5):
        _write(ch_client, db, f"due-{n}", expired_hours_ago=50 - 2 * n)
    # A key with two due versions is one head, at its head's expiry: after "due-0".
    _write(ch_client, db, "due-twice", expired_hours_ago=60)
    _write(ch_client, db, "due-twice", version=2, expired_hours_ago=49)
    # Keys whose expired version is still a physical row under a head that is not due.
    # Each sorts before every due head by the expiry of that version.
    for n in range(12):
        key = f"handled-{n:02d}"
        _write(ch_client, db, key, expired_hours_ago=500 + n)
        if n % 3 == 0:  # the sweep's tombstone
            _write(ch_client, db, key, version=2, tombstoned=True)
        elif n % 3 == 1:  # the sweep's demote
            _write(ch_client, db, key, version=2)
        else:  # a writer renewed it
            _write(ch_client, db, key, version=2, expires_in_hours=24)
    # Heads that keep a past expiry and are not due: locked after they expired, or
    # deleted before a pass reached them. They are the oldest expiries of all.
    for n in range(3):
        _write(ch_client, db, f"locked-since-{n}", expired_hours_ago=700 + n)
        _write(
            ch_client,
            db,
            f"locked-since-{n}",
            version=2,
            expired_hours_ago=700 + n,
            lock_mode="read_only",
        )
        _write(ch_client, db, f"deleted-{n}", expired_hours_ago=800 + n)
        _write(ch_client, db, f"deleted-{n}", version=2, expired_hours_ago=800 + n, tombstoned=True)
    # Rows that are due and not the sweep's: a lock that refuses the post-action, and a
    # namespace whose table TTL deletes its rows.
    _write(ch_client, db, "locked", expired_hours_ago=900, lock_mode="read_only")
    ch_client.command(
        f"INSERT INTO {db}.namespaces (org, namespace, owner_email, retention_days) "
        f"SELECT '{ORG}', 'kept', '', 30"
    )
    _write(ch_client, db, "ttl-managed", expired_hours_ago=900, namespace="kept")

    tag = f"itest-expiry-{uuid.uuid4().hex[:8]}"
    # A batch smaller than the rows that are not due: they sort first by expiry, and
    # none of them is returned or takes a slot.
    assert _find(env, f"{tag}-3", 3) == ["due-0", "due-twice", "due-1"]
    assert _find(env, f"{tag}-all", 10) == [
        "due-0",
        "due-twice",
        "due-1",
        "due-2",
        "due-3",
        "due-4",
    ]


def test_under_a_patch_part_the_read_leaves_the_values_of_the_other_rows_alone(
    ch_client: Any, copy: tuple[str, dict[str, str]]
) -> None:
    db, env = copy
    _fill(ch_client, db, rows=50_000, value_bytes=2_000, key_bytes=800)
    for n in range(3):
        _write(ch_client, db, f"due-{n}", expired_hours_ago=10 - n)
    _leave_a_patch_part(ch_client, db)
    values = _stored_bytes(ch_client, db, "value")
    keys = _stored_bytes(ch_client, db, "memory_key")
    assert values >= 50_000 * 2_000 and keys >= 50_000 * 800

    tag = f"itest-expiry-{uuid.uuid4().hex[:8]}"
    assert _find(env, tag, 500) == ["due-0", "due-1", "due-2"]
    read_bytes, _ = _batch_statement(ch_client, tag)
    # The statement reads the probe's columns over the table and every column of the
    # granules its keys are in; the values of the other rows stay on disk.
    assert read_bytes < values / 10, (read_bytes, values)
    # And so do their keys: the read of the heads is cut by the primary key to the keys
    # that hold a qualifying row. Uncut, FINAL merges on the key of every row.
    assert read_bytes < keys / 4, (read_bytes, keys)


def test_a_backlog_past_the_index_set_bound_is_read_without_its_keys_in_the_index(
    ch_client: Any, copy: tuple[str, dict[str, str]]
) -> None:
    db, env = copy
    due = 20 * _INDEX_SET_MAX_KEYS
    _fill(ch_client, db, rows=50_000, value_bytes=2_000)
    # "d0000000" expired first.
    ch_client.command(
        f"INSERT INTO {db}.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, expires_at) "
        f"SELECT '{ORG}', 'ns', 'agent', '-', '-', "
        "concat('d', leftPad(toString(number), 7, '0')), 'semantic', repeat('w', 2000), 1, "
        f"now() - INTERVAL ({due} - number) MINUTE FROM numbers({due})"
    )
    _leave_a_patch_part(ch_client, db, required=False)
    stored = _stored_bytes(ch_client, db, "value")

    tag = f"itest-expiry-{uuid.uuid4().hex[:8]}"
    assert _find(env, tag, 3) == ["d0000000", "d0000001", "d0000002"]
    read_bytes, memory = _batch_statement(ch_client, tag)
    # The keys that hold a qualifying row are past the bound, so ClickHouse filters by
    # them without preparing them for the primary index, which alone takes several
    # times this much memory.
    assert memory < 256 * 1024 * 1024, memory
    # The batch's keys still prune the read of its rows: the values of the due rows
    # outside the batch stay on disk.
    assert read_bytes < stored / 10, (read_bytes, stored)
