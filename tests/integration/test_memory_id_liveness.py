"""`live_heads` and `id_liveness.live_or_merged` against the stores of a server of each
storage authority: a memory a consolidation merged exists through its summary, a
deleted one is gone, and a merged one restored and deleted again is gone."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.datetimes import to_naive_utc_second
from tests.integration._consolidation import (
    AGENT,
    VALUES,
    Call,
    caller,
    consolidated,
    merge_answer,
    process_stores,
    run_rows,
    written,
)
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org


@pytest.fixture
def org() -> str:
    return unique_org("id-liveness")


@pytest.fixture
def namespace() -> str:
    return f"live-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def call(control_plane_url: str, mint_test_token: Any, org: str) -> Call:
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer", "admin"])
    return caller(control_plane_url, token, org)


@pytest.fixture
async def stores(control_plane_url: str) -> AsyncIterator[Any]:
    async with process_stores(control_plane_url) as ch:
        yield ch


async def _deleted(call: Call, namespace: str, key: str) -> None:
    r = await call("memory.delete", {"namespace": namespace, "agent": AGENT, "memory_key": key})
    assert r.status_code == 200, r.text


async def test_live_heads_under_each_storage_authority(
    call: Call, stores: Any, org: str, namespace: str
) -> None:
    """A live head and a deleted one, as the authority holds them: fails when a head is
    missing, a deleted head carries no time, or a namespace filter lets another through."""
    import server.memory.store as memory_repo
    from server.memory.store import IdHead

    unrelated = {"k1": "the kitchen kettle is descaled monthly", "k2": "the bike shed is green"}
    ids = await written(call, namespace, unrelated)
    await _deleted(call, namespace, "k2")
    absent = str(uuid.uuid4())
    heads = await memory_repo.live_heads(org, [ids["k2"], absent, ids["k1"]], strong=True)
    by_id = {h.memory_id: h for h in heads}
    assert sorted(by_id) == sorted(ids.values())
    assert by_id[ids["k1"]] == IdHead(namespace, ids["k1"], None, "active", False)
    deleted = by_id[ids["k2"]]
    assert (deleted.namespace, deleted.status, deleted.redacted) == (namespace, "active", False)
    assert deleted.tombstoned_at is not None
    assert deleted.tombstoned_at == to_naive_utc_second(deleted.tombstoned_at)
    assert await memory_repo.live_heads(org, list(ids.values()), [namespace], strong=True) == heads
    assert await memory_repo.live_heads(org, list(ids.values()), ["elsewhere"], strong=True) == []
    assert await memory_repo.live_heads(org + "-other", list(ids.values()), strong=True) == []
    # the holders an op addressed by the id reads
    assert await memory_repo.namespaces_of_id(org, ids["k1"], strong=True) == [namespace]
    assert await memory_repo.namespaces_of_id(org, ids["k2"], strong=True) == []


async def test_a_merged_memory_exists_and_a_deleted_one_is_gone(
    monkeypatch: pytest.MonkeyPatch, call: Call, stores: Any, org: str, namespace: str
) -> None:
    """After a merge every merged id exists through the summary. A row its writer deletes
    is gone, and so is a merged row restored and deleted again: its later tombstone is
    not the run's."""
    from server.memory.app.id_liveness import live_or_merged

    ids = await written(call, namespace, VALUES)
    out = await consolidated(
        monkeypatch, stores, org, namespace, rows=3, answer=merge_answer("summary")
    )
    assert len(out.consolidated) == 1, out
    [run] = await run_rows(stores, org, namespace)
    # written after the merge, so it is no member of the cluster
    ids |= await written(call, namespace, {"other": "the kitchen kettle is descaled monthly"})
    pairs = [(namespace, i) for i in [*ids.values(), run["output_memory_id"], str(uuid.uuid4())]]
    known = pairs[:-1]

    async def _existing() -> set[tuple[str, str]]:
        answer = await live_or_merged(org, pairs, strong=True)
        assert list(answer) == pairs
        return {pair for pair, exists in answer.items() if exists}

    assert await _existing() == set(known)  # and not the id no key holds

    await _deleted(call, namespace, "other")
    assert await _existing() == set(known) - {(namespace, ids["other"])}

    # A tombstone in the run's own second would equal the run's time: wait it out.
    ran_at = to_naive_utc_second(run["ran_at"])

    async def _a_later_second() -> bool:
        return to_naive_utc_second(datetime.now(UTC)) > ran_at

    await eventually(_a_later_second, max_wait=5, description="the run's second to pass")
    restored = await call(
        "memory.restore", {"namespace": namespace, "agent": AGENT, "memory_key": "k1"}
    )
    assert restored.status_code == 200 and restored.json()["restored"], restored.text
    assert (namespace, ids["k1"]) in await _existing()  # live again
    await _deleted(call, namespace, "k1")
    gone = {(namespace, ids["other"]), (namespace, ids["k1"])}
    assert await _existing() == set(known) - gone
