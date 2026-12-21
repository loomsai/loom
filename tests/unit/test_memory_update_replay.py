"""A keyed memory.update or memory.update_by_id applies once.

Under ClickHouse the revision a keyed update writes carries `client_op_id`, its scoped
key and body hash, and nothing else carries it: a resend whose stored answer is missing
finds that revision and answers it, a resend with another body is refused, and a
history that cannot answer refuses the resend. Under Postgres the revision commits the
key once every replica answers such a key in the update's shape, and a resend whose
answer was lost is answered from the journal in that shape.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from server.core import ch, idempotency
from server.memory.store import MemoryRow, build_memory_version_row, history
from server.memory.store.delete_checks import checked_state_sha256
from server.memory.store.rows import memory_head_state

_ID = "22222222-2222-2222-2222-222222222222"


def _head(**overrides: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": _ID,
        "org": "acme",
        "namespace": "team",
        "agent": "cursor",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "deploy_day",
        "memory_type": "semantic",
        "value": "Tuesday",
        "version": 100,
        "expires_at": None,
        "confidence": 1.0,
        "pinned": False,
        "created_at": datetime(2026, 1, 1),
    }
    return MemoryRow(**(base | overrides))


class _History:
    """loom.memory_versions as the lookup reads it: the settings each statement is sent
    with, and one answer row."""

    def __init__(self, found: dict[str, Any] | None) -> None:
        self.found = found
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any], **_: Any) -> Any:
        self.sent.append((sql, params, ch.statement_settings(sql)))
        return self.found


async def test_the_lookup_reads_the_first_revision_the_key_recorded() -> None:
    found = {"version": 120, "content_sha256": b"a" * 64, "client_op_id": "key-1.h1"}
    table = _History(found)
    got = await history.revision_by_client_op(_head(), "key-1", since=7, ch=table)  # type: ignore[arg-type]
    assert got == (120, "a" * 64, "h1")  # the FixedString hash as text, the body hash
    [(sql, params, settings)] = table.sent
    # Every version of the memory is kept: no FINAL, the earliest the key wrote first.
    assert "FINAL" not in sql and "ORDER BY version LIMIT 1" in sql
    assert "startsWith(client_op_id, {prefix:String})" in sql
    assert params["prefix"] == "key-1." and params["since"] == 7 and params["id"] == _ID
    assert (params["org"], params["ns"], params["a"], params["k"]) == (
        "acme",
        "team",
        "cursor",
        "deploy_day",
    )
    # A decision read with sequential consistency: missing the revision writes it again.
    assert settings["use_query_condition_cache"] == 0
    assert settings["select_sequential_consistency"] == 1


async def test_a_memory_the_key_never_revised_has_no_keyed_revision() -> None:
    table = _History(None)
    assert await history.revision_by_client_op(_head(), "key-1", since=0, ch=table) is None  # type: ignore[arg-type]


def test_only_the_keyed_revision_names_its_key() -> None:
    keyed = _head(client_op_id="key-1.h1")
    assert keyed.client_op_id == "key-1.h1"  # the head carries what its row holds
    # Every later version built from a keyed one, a copy included, names no key.
    assert build_memory_version_row(keyed)["client_op_id"] == ""
    assert build_memory_version_row(_head(), client_op_id="key-2.h2")["client_op_id"] == (
        "key-2.h2"
    )


def test_the_key_stamp_is_not_part_of_the_checked_state() -> None:
    """A delete's recovery compares the hash of the head it checked, and a build without
    the column hashes a head with no such key: the stamp leaves both unchanged, so a
    delete checked on one build is recovered on the other."""
    keyed = _head(client_op_id="key-1.h1")
    assert "client_op_id" not in (memory_head_state(keyed) or {})
    assert memory_head_state(keyed) == memory_head_state(_head())
    assert checked_state_sha256(keyed) == checked_state_sha256(_head())


@pytest.mark.parametrize(
    ("operation", "expected", "row_namespace"),
    [
        (
            "memory.update",
            {
                "updated": True,
                "memory_id": _ID,
                "memory_key": "deploy_day",
                "new_version": 120,
                "content_sha256": "a" * 64,
            },
            "",
        ),
        # Addressed by the row's id: served on the namespace that holds the row.
        (
            "memory.update_by_id",
            {"updated": True, "new_version": 120, "content_sha256": "a" * 64},
            "team",
        ),
    ],
)
async def test_a_committed_update_replays_in_its_own_answer_shape(
    operation: str, expected: dict[str, Any], row_namespace: str
) -> None:
    revision = {
        "namespace": "team",
        "seq": 1,
        "memory_key": "deploy_day",
        "memory_id": _ID,
        "version": 120,
        "content_sha256": "a" * 64,
    }
    conn = Mock(fetch=AsyncMock(return_value=[revision]))
    hit = await idempotency._committed_hit(
        conn, {"operation": operation, "revisions": [["acme", "team", 1]]}
    )
    assert hit.status_code == 200
    assert hit.body == expected | {"idempotent_replay": "committed"}
    assert hit.headers == {"X-Loom-Idempotent-Replay": "committed"}
    assert hit.row_namespace == row_namespace


def test_the_update_ops_commit_their_key_with_their_revision() -> None:
    assert {"memory.update", "memory.update_by_id"} <= idempotency.COMMITTED_REPLAY_OPS


class _Fleet:
    """The fleet `_commits_key` reads: each migration it asked about, and whether every
    replica runs it."""

    def __init__(self) -> None:
        self.asked: list[int] = []
        self.ready = False

    async def fleet_at(self, _ch: Any, migration: int) -> bool:
        self.asked.append(migration)
        return self.ready


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> _Fleet:
    from server.memory.app import update

    read = _Fleet()
    monkeypatch.setattr(update, "fleet_at", read.fleet_at)
    monkeypatch.setattr(update, "get_client", lambda: None)
    return read


async def test_an_update_commits_its_key_only_once_every_replica_reads_it(
    fleet: _Fleet,
) -> None:
    """Under Postgres an earlier build answers a committed memory.update_by_id key in
    memory.set's shape, so the key is committed with the revision only once the whole
    fleet runs the build that answers it in the update's own shape; until then the key
    keeps the stored answer every build reads."""
    from server.memory.app import update

    assert await update._commits_key(True) is False  # no key bound: nothing to commit
    assert fleet.asked == []
    bound = idempotency._bound.set(("acme", "scoped-key", 1))
    op = idempotency._bound_op.set("memory.update_by_id")
    try:
        assert await update._commits_key(False) is False  # a pipeline's revision
        assert await update._commits_key(True) is False  # an earlier build still serves
        assert fleet.asked == [update.KEYED_UPDATE_MIGRATION]
        fleet.ready = True
        assert await update._commits_key(True) is False  # the answer is kept a minute
        assert fleet.asked == [update.KEYED_UPDATE_MIGRATION]
        update._keyed_fleet.clear()  # the minute is over
        assert await update._commits_key(True) is True
        assert await update._commits_key(True) is True
        assert fleet.asked == [update.KEYED_UPDATE_MIGRATION] * 2
    finally:
        idempotency._bound_op.reset(op)
        idempotency._bound.reset(bound)


def test_the_fleet_gate_names_the_migration_that_adds_the_key() -> None:
    from pathlib import Path

    from server.memory.app import update

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [named] = migrations.glob(f"{update.KEYED_UPDATE_MIGRATION:03d}_*.sql")
    assert named.name == "286_memory_client_op_id.sql"
