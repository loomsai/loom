"""Retention stamps against a live ClickHouse: a row written through `ch.insert`
carries its namespace's and its org's retention, a copy into another namespace carries
the target's, each table is due the lowerings it has not recalculated, and a
recalculation of a partition is told from an earlier one of the same partition.

Every row belongs to a fresh org (`unique_org`), purged at session end.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.erasure.domain.retention_restamp import Entry
from server.erasure.store import retention_recalc as store
from server.erasure.store.mutations import latest_mutation
from server.identity.app import registration, retention_stamp
from tests.integration._resources import unique_org


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


def _conversation(org: str, namespace: str, i: int) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "agent": "a",
        "thread_id": "s",
        "msg_id": f"m{i}",
        "role": "user",
        "content": f"turn {i}",
        "ts": naive_utc_now(),
    }


async def _directory(ch: Any, org: str, namespace: str, days: int, changed_ago_s: float) -> None:
    at = naive_utc_now() - timedelta(seconds=changed_ago_s)
    await ch.execute(
        "INSERT INTO loom.namespaces (org, namespace, owner_email, retention_days,"
        " retention_changed_at, updated_at) VALUES ({org:String}, {ns:String}, 'a@example.com',"
        " {d:UInt16}, {at:DateTime64(3)}, now())",
        params={"org": org, "ns": namespace, "d": days, "at": at},
        settings={"async_insert": 0},
    )
    retention_stamp.forget(org, namespace)


async def _stamps(ch: Any, org: str) -> list[tuple[str, int, int]]:
    rows = await ch.query_all(
        "SELECT namespace, retention_days, org_retention_days FROM loom.conversations"
        " WHERE org = {org:String} ORDER BY namespace",
        params={"org": org},
    )
    return [(r["namespace"], r["retention_days"], r["org_retention_days"]) for r in rows]


@pytest.mark.asyncio
async def test_an_inserted_row_carries_its_namespace_and_org_retention(ch: Any) -> None:
    org = unique_org("stamps")
    await _directory(ch, org, "kept", 30, 0)
    await ch.execute(
        "INSERT INTO loom.org_retention (org, retention_days, version)"
        " VALUES ({org:String}, 90, 1)",
        params={"org": org},
        settings={"async_insert": 0},
    )
    await ch.insert(
        "loom.conversations",
        [_conversation(org, "kept", 1), _conversation(org, "plain", 2)],
        settings={"async_insert": 0},
    )
    assert await _stamps(ch, org) == [("kept", 30, 90), ("plain", 0, 90)]


@pytest.mark.asyncio
async def test_a_copied_chunk_carries_the_target_namespaces_stamps(ch: Any) -> None:
    from server.knowledge.app import chunk_writes

    org = unique_org("copy")
    await _directory(ch, org, "src", 0, 0)
    await _directory(ch, org, "dst", 30, 0)
    chunk = {
        "org": org,
        "namespace": "src",
        "source_uri": "doc://a",
        "chunk_idx": 0,
        "content": "a chunk",
        "embedding_model": "m",
        "embedding": [],
        "doc_version": 1,
    }
    await ch.insert("loom.chunks", [chunk], settings={"async_insert": 0})
    assert await chunk_writes.copy_revision(
        org,
        "src",
        "doc://a",
        revision=0,
        upto_version=1,
        to_namespace="dst",
        to_version=2,
        to_revision=1,
    )
    rows = await ch.query_all(
        "SELECT namespace, retention_days FROM loom.chunks WHERE org = {org:String}"
        " ORDER BY namespace",
        params={"org": org},
    )
    assert [(r["namespace"], r["retention_days"]) for r in rows] == [("dst", 30), ("src", 0)]


@pytest.mark.asyncio
async def test_each_table_is_due_the_lowerings_it_has_not_recalculated(ch: Any) -> None:
    org = unique_org("due")
    lowered = naive_utc_now().replace(microsecond=0)
    for namespace in ("a", "b"):
        await ch.execute(
            "INSERT INTO loom.namespaces (org, namespace, owner_email, retention_days,"
            " retention_lowered_at, updated_at) VALUES ({org:String}, {ns:String},"
            " 'a@example.com', 7, {at:DateTime64(3)}, now())",
            params={"org": org, "ns": namespace, "at": lowered},
            settings={"async_insert": 0},
        )
    covered = Entry(org, "a", lowered, 7, lowered_at=lowered, recalc_lowered_at=lowered)
    await store.record("loom.chunks", [covered], ch=ch)
    due = await store.due(["loom.chunks", "loom.conversations"], ch=ch)
    mine = {t: [e.namespace for e in rows if e.org == org] for t, rows in due.items()}
    assert mine == {"loom.chunks": ["b"], "loom.conversations": ["a", "b"]}
    # Each carries its directory value, which a restamp of it would write.
    assert {e.days for rows in due.values() for e in rows if e.org == org} == {7}


@pytest.mark.destructive
@pytest.mark.asyncio
async def test_a_recalculation_is_told_from_an_earlier_one_of_the_partition(ch: Any) -> None:
    """Sets a TTL that deletes nothing on loom.conversations, which every tenant shares."""
    await ch.execute(
        "ALTER TABLE loom.conversations MODIFY TTL ts + INTERVAL 36500 DAY"
        " SETTINGS materialize_ttl_after_modify = 0"
    )
    try:
        await _recalculations(ch)
    finally:
        await ch.execute("ALTER TABLE loom.conversations REMOVE TTL")


async def _recalculations(ch: Any) -> None:
    org = unique_org("recalc")
    await ch.insert(
        "loom.conversations", [_conversation(org, "ns", 1)], settings={"async_insert": 0}
    )
    (row,) = await ch.query_all(
        "SELECT DISTINCT _partition_id AS p FROM loom.conversations WHERE org = {org:String}",
        params={"org": org},
    )
    partition = str(row["p"])
    since = await store.server_now(ch=ch) - timedelta(seconds=5)
    assert not await store.check_or_submit_recalculation(
        "loom.conversations", partition, since=since, ch=ch
    )
    await _finished(ch, partition, since)
    await asyncio.sleep(1.5)
    # the finished run is older than `later`: a round started after it submits its own
    later = await store.server_now(ch=ch)
    assert not await store.check_or_submit_recalculation(
        "loom.conversations", partition, since=later, ch=ch
    )
    tag = store._materialize_tag(partition)
    assert await latest_mutation("loom.conversations", tag, since=later, ch=ch) is not None
    await _finished(ch, partition, later)  # before the TTL it recalculates under goes


async def _finished(ch: Any, partition: str, since: Any) -> None:
    for _ in range(60):
        if await store.check_or_submit_recalculation(
            "loom.conversations", partition, since=since, ch=ch
        ):
            return
        await asyncio.sleep(1)
    raise AssertionError("the recalculation never finished")


@pytest.mark.asyncio
async def test_a_read_at_another_time_takes_the_org_default_as_its_window(ch: Any) -> None:
    from server.memory.store.past_time import _DIRECTORY_LEG_SQL

    org = unique_org("window")
    await _directory(ch, org, "own", 30, 0)
    await _directory(ch, org, "inherits", 0, 0)
    await ch.execute(
        "INSERT INTO loom.org_retention (org, retention_days, version)"
        " VALUES ({org:String}, 90, 1)",
        params={"org": org},
        settings={"async_insert": 0},
    )
    for ns, days in (("own", 30), ("inherits", 90)):
        (row,) = await ch.query_all(_DIRECTORY_LEG_SQL, params={"org": org, "ns": ns})
        assert int(row["newest"]) == days
        assert await registration.namespace_retention_days(org, ns, ch=ch) == days
