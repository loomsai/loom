"""A kind row's state carries through every write, deleting one retires its record, and a
row with kind state is never consolidated, end to end.

A hypothesis's status is written through the store in the test process, where the
status writer writes it. A `memory.set`, `memory.update_by_id` or `memory.bulk_set` of
the key afterwards keeps it, and drops a reserved tag the caller sends. A `memory.move`
carries it to the new key, and a row with no state moved onto that key holds none. A
delete of the row retires its record of the `hypothesis` schema. Two near-identical
hypotheses are never consolidation candidates; two near-identical captured decisions are,
and stop being candidates once one has a typed record. The consolidation is the handler in
this process with the merge model stubbed. Runs against a real Control Plane + ClickHouse
(LOOM_BASE_URL) of either storage authority; the fake embedder and LLM do.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tests.integration._consolidation import (
    AGENT,
    VALUES,
    Call,
    caller,
    consolidated,
    merge_answer,
    process_stores,
)
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

KEY = "hyp:warm-cache"
CLAIM = "Warming the cache before a deploy halves the first-minute latency"
REFUTED = ["kind-status:refuted", "kind-status-by:exp:cache-run", "kind-status-on:2026-12-14"]
SENT = ["Kind-Status:open", "set-aside:priority", "cache"]


@pytest.fixture
def org() -> str:
    return unique_org("kind-carry")


@pytest.fixture
def namespace() -> str:
    return f"carry-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def call(control_plane_url: str, mint_test_token: Any, org: str) -> Call:
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer", "admin"])
    return caller(control_plane_url, token, org)


@pytest.fixture
async def stores(control_plane_url: str) -> AsyncIterator[Any]:
    async with process_stores(control_plane_url) as ch:
        yield ch


async def _ok(call: Call, op: str, namespace: str, **body: Any) -> dict[str, Any]:
    r = await call(op, {"namespace": namespace, "agent": AGENT, **body})
    assert r.status_code == 200, (op, r.text)
    out: dict[str, Any] = r.json()
    return out


async def _add_tags(ch: Any, org: str, namespace: str, memory_id: str, tags: list[str]) -> None:
    """Write a version of the row holding `tags` as well, through the store."""
    from server.memory.store.lifecycle import write_versions_by_ids

    written = await write_versions_by_ids(
        org,
        [memory_id],
        lambda row: {"tags": [*row.tags, *tags]},
        namespace=namespace,
        ch=ch,
        strong=True,
        carry=("tags",),
    )
    assert written == 1


async def _refuted(call: Call, stores: Any, org: str, namespace: str) -> dict[str, Any]:
    written = await _ok(
        call, "memory.set", namespace, memory_key=KEY, value=CLAIM, memory_type="hypothesis"
    )
    await _add_tags(stores, org, namespace, written["memory_id"], REFUTED)
    got = await _ok(call, "memory.get", namespace, memory_key=KEY)
    assert got["kind_state"]["status"] == "refuted", got
    return written


def _kept(got: dict[str, Any], plain: str) -> None:
    assert got["kind_state"]["status"] == "refuted", got
    assert got["kind_state"]["status_by"] == "exp:cache-run"
    assert plain in got["tags"] and set(REFUTED) <= set(got["tags"]), got["tags"]
    assert not {"Kind-Status:open", "kind-status:open", "set-aside:priority"} & set(got["tags"])


async def test_every_write_keeps_a_hypothesis_state(
    call: Call, stores: Any, org: str, namespace: str
) -> None:
    written = await _refuted(call, stores, org, namespace)

    await _ok(
        call,
        "memory.set",
        namespace,
        memory_key=KEY,
        value=f"{CLAIM}, measured on staging",
        memory_type="hypothesis",
        tags=SENT,
    )
    _kept(await _ok(call, "memory.get", namespace, memory_key=KEY), "cache")

    await _ok(
        call, "memory.update_by_id", namespace, memory_id=written["memory_id"], tags=[*SENT, "w"]
    )
    _kept(await _ok(call, "memory.get", namespace, memory_key=KEY), "w")

    entry = {"memory_key": KEY, "value": CLAIM, "memory_type": "hypothesis", "tags": SENT}
    await _ok(call, "memory.bulk_set", namespace, entries=[entry])
    _kept(await _ok(call, "memory.get", namespace, memory_key=KEY), "cache")


async def test_a_move_carries_the_sources_state_and_no_other(
    call: Call, stores: Any, org: str, namespace: str
) -> None:
    from server.memory.domain.record_kinds import is_reserved

    await _refuted(call, stores, org, namespace)
    moved = f"{KEY}-moved"
    await _ok(call, "memory.move", namespace, from_key=KEY, to_key=moved, tags=SENT)
    _kept(await _ok(call, "memory.get", namespace, memory_key=moved), "cache")

    # A hypothesis with no state moved onto that key: the refuted claim's state is not its.
    other = f"{KEY}-other"
    value = "Warming the cache before a deploy changes nothing"
    await _ok(
        call, "memory.set", namespace, memory_key=other, value=value, memory_type="hypothesis"
    )
    await _ok(call, "memory.move", namespace, from_key=other, to_key=moved)
    got = await _ok(call, "memory.get", namespace, memory_key=moved)
    assert got["value"] == value and got["kind_state"]["status"] == "open", got
    assert not any(map(is_reserved, got["tags"])), got["tags"]


async def test_deleting_a_hypothesis_retires_its_record(
    call: Call, stores: Any, org: str, namespace: str
) -> None:
    from server.memory.app.kind_records import ensure_kind_schema
    from server.memory.domain.record_kinds import KINDS

    await _ok(call, "memory.set", namespace, memory_key=KEY, value=CLAIM, memory_type="hypothesis")
    await ensure_kind_schema(org, namespace, KINDS["hypothesis"])
    fields = {"name": {"value": "warm cache"}, "claim": {"value": CLAIM}}
    record = await _ok(
        call,
        "memory.record.write",
        namespace,
        schema_name="hypothesis",
        memory_key=KEY,
        fields=fields,
    )
    await _ok(call, "memory.delete", namespace, memory_key=KEY)

    async def _retired() -> bool:
        out = await _ok(call, "memory.record.history", namespace, record_id=record["record_id"])
        return [r["status"] for r in out["rows"]][:1] == ["tombstoned"]

    await eventually(_retired, max_wait=30, description="the hypothesis record retired")


async def test_consolidation_never_clusters_hypotheses(
    monkeypatch: pytest.MonkeyPatch, call: Call, stores: Any, org: str, namespace: str
) -> None:
    for key in ("k1", "k2"):
        await _ok(call, "memory.set", namespace, memory_key=key, value=VALUES[key])
        await _ok(
            call,
            "memory.set",
            namespace,
            memory_key=f"hyp:{key}",
            value=VALUES[key],
            memory_type="hypothesis",
        )
    out = await consolidated(monkeypatch, stores, org, namespace, rows=2, answer=merge_answer("k1"))
    assert [r.canonical_key for r in out.consolidated] == ["k1"], out
    named = {k for r in out.consolidated for k in r.merged_keys}
    assert not any(k.startswith("hyp:") for k in named), out


async def test_captured_decisions_still_cluster_and_recorded_ones_do_not(
    monkeypatch: pytest.MonkeyPatch, call: Call, stores: Any, org: str
) -> None:
    from server.memory.app.kind_records import ensure_kind_schema
    from server.memory.domain.record_kinds import KINDS

    captured, recorded = (f"decide-{uuid.uuid4().hex[:8]}" for _ in range(2))
    for namespace in (captured, recorded):
        for key in ("k1", "k2"):
            await _ok(
                call,
                "memory.set",
                namespace,
                memory_key=key,
                value=VALUES[key],
                memory_type="decision",
                tags=["decision"],
            )
    out = await consolidated(monkeypatch, stores, org, captured, rows=2, answer=merge_answer("k1"))
    assert [r.canonical_key for r in out.consolidated] == ["k1"], out

    await ensure_kind_schema(org, recorded, KINDS["decision"])
    fields = {
        name: {"value": VALUES["k1"]} for name in ("category", "scenario", "reasoning", "outcome")
    }
    await _ok(
        call,
        "memory.record.write",
        recorded,
        schema_name="decision",
        memory_key="k1",
        fields=fields,
    )
    out = await consolidated(monkeypatch, stores, org, recorded, rows=1, answer=merge_answer("k1"))
    assert out.consolidated == [], out
