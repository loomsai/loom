"""`keys_held`: which memory keys a namespace holds a live row at now."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.memory.app import key_holders
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG, NS = "o", "ns"
# When a deleted row was deleted: any time, since only whether it is set is read.
_GONE = datetime(2026, 1, 1, tzinfo=UTC)


def _row(key: str, *, deleted: bool = False) -> dict[str, Any]:
    return {"memory_key": key, "tombstoned_at": _GONE if deleted else None}


def test_a_key_with_only_deleted_rows_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key counts while any row at it is not deleted: one whose rows are all deleted,
    and one the namespace never held, are not held. No key, no read."""
    asked: list[tuple[str, str, list[str]]] = []

    async def rows_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        asked.append((org, namespace, list(keys)))
        return [
            _row("live"),
            # The namespace's own row is deleted and another identity's is live.
            _row("mixed", deleted=True),
            _row("mixed"),
            _row("deleted", deleted=True),
            _row("deleted", deleted=True),
        ]

    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    keys = ["mixed", "deleted", "live", "never-held", "live", ""]
    assert asyncio.run(key_holders.keys_held(ORG, NS, keys)) == {"live", "mixed"}
    assert asked == [(ORG, NS, ["deleted", "live", "mixed", "never-held"])]
    assert asyncio.run(key_holders.keys_held(ORG, NS, ["", ""])) == set()
    assert len(asked) == 1


@pytest.mark.parametrize("postgres", [False, True])
def test_the_store_reads_sequentially_only_under_clickhouse(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Under the Postgres authority every caller reads inside the barrier, which decides
    whether the read is sequential; under ClickHouse the statement asks for it itself."""
    from server.core import pg

    sent: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append(sql)
            return []

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    asyncio.run(memory_repo.rows_at_keys(ORG, NS, ["k"], ch=_CH()))
    (sql,) = sent
    assert ("select_sequential_consistency" in sql) is not postgres


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_live_row_of_any_identity_holds_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run against the table: the store's two rows a key are enough to tell a key some
    identity still holds from one whose every row is deleted, in the namespace asked."""

    def memory(key: str, agent: str, *, deleted: bool = False, namespace: str = NS) -> str:
        gone = "now64(3)" if deleted else "NULL"
        return (
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            " value, version, tombstoned_at) VALUES"
            f" ('{ORG}', '{namespace}', '{agent}', '-', '-', '{key}', 'v', 1, {gone})"
        )

    local = LocalCH(
        ddl("memory"),
        memory("own-deleted-other-live", "-", deleted=True),
        memory("own-deleted-other-live", "a", deleted=True),
        memory("own-deleted-other-live", "b"),
        memory("all-deleted", "-", deleted=True),
        memory("all-deleted", "a", deleted=True),
        memory("elsewhere", "-", namespace="other"),
        memory("live", "a"),
    )
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: local)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: local)
    keys = ["own-deleted-other-live", "all-deleted", "elsewhere", "live"]
    assert asyncio.run(key_holders.keys_held(ORG, NS, keys)) == {"own-deleted-other-live", "live"}


def test_the_holder_read_waits_for_published_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read runs inside `published_reads` of the namespace, so under the Postgres
    authority it starts once ClickHouse holds what the namespace committed; a wait that
    fails fails the answer and reads nothing."""
    trail: list[Any] = []
    behind = False

    @asynccontextmanager
    async def published(org: str, namespaces: Any, *args: Any, **kw: Any) -> AsyncIterator[None]:
        # No `skip`: the wait is not allowed to pass with what ClickHouse holds.
        trail.append(("wait", org, list(namespaces), args, kw))
        if behind:
            raise ProjectionBehindError("ClickHouse is behind")
        yield
        trail.append("left")

    async def rows_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        trail.append("read")
        return [_row("k")]

    monkeypatch.setattr(pg_validation, "published_reads", published)
    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    assert asyncio.run(key_holders.keys_held(ORG, NS, ["k"])) == {"k"}
    assert trail == [("wait", ORG, [NS], (), {}), "read", "left"]
    behind = True
    with pytest.raises(ProjectionBehindError):
        asyncio.run(key_holders.keys_held(ORG, NS, ["k"]))
    assert trail.count("read") == 1
