"""What a consolidation run records in `loom.consolidation_runs`: the ids of the rows it
tombstoned, the id of the summary it wrote, and the time on the tombstones. Run against
a server of each storage authority; the consolidation is the handler in this process
with the merge model stubbed."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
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

_ZERO_UUID = "00000000-0000-0000-0000-000000000000"


@pytest.fixture
def org() -> str:
    return unique_org("merge-ids")


@pytest.fixture
def namespace() -> str:
    return f"merge-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def call(control_plane_url: str, mint_test_token: Any, org: str) -> Call:
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer", "admin"])
    return caller(control_plane_url, token, org)


@pytest.fixture
async def stores(control_plane_url: str) -> AsyncIterator[Any]:
    async with process_stores(control_plane_url) as ch:
        yield ch


@pytest.mark.parametrize("canonical_key", ["k2", "summary"])
async def test_both_storage_authorities_record_the_same_ids(
    monkeypatch: pytest.MonkeyPatch,
    call: Call,
    stores: Any,
    org: str,
    namespace: str,
    canonical_key: str,
) -> None:
    """Three rows merged, into a member's key and into a key of the summary's own. Fails
    when the run's sources are not the tombstoned heads, its output is not the summary,
    or its time is not the tombstones' as the authority holds it."""
    import server.memory.store as memory_repo

    ids = await written(call, namespace, VALUES)
    out = await consolidated(
        monkeypatch, stores, org, namespace, rows=3, answer=merge_answer(canonical_key)
    )
    assert [r.canonical_key for r in out.consolidated] == [canonical_key], out
    [run] = await run_rows(stores, org, namespace)
    summary = await call(
        "memory.get", {"namespace": namespace, "agent": AGENT, "memory_key": canonical_key}
    )
    assert summary.status_code == 200, summary.text
    summary_id = summary.json()["memory_id"]
    merged = sorted(i for i in ids.values() if i != summary_id)
    assert len(merged) == (2 if canonical_key == "k2" else 3)
    assert (summary_id == ids["k2"]) == (canonical_key == "k2")

    heads = await memory_repo.live_heads(org, [*ids.values(), summary_id], [namespace], strong=True)
    tombstoned = {h.memory_id: h.tombstoned_at for h in heads if h.tombstoned_at is not None}
    assert sorted(tombstoned) == merged
    assert [h.memory_id for h in heads if h.tombstoned_at is None] == [summary_id]

    assert (run["status"], run["failure_reason"]) == ("written", "")
    assert sorted(run["source_memory_ids"]) == merged
    assert run["output_memory_id"] == summary_id
    assert run["output_memory_key"] == canonical_key
    ran_at = to_naive_utc_second(run["ran_at"])
    assert {to_naive_utc_second(at) for at in tombstoned.values()} == {ran_at}


async def test_consolidations_list_answers_the_ids(
    monkeypatch: pytest.MonkeyPatch, call: Call, stores: Any, org: str, namespace: str
) -> None:
    """`consolidations.list` answers a written run's ids, and an empty list with the zero
    UUID for a run that wrote no summary."""
    ids = await written(call, namespace, VALUES)
    failed = await consolidated(monkeypatch, stores, org, namespace, rows=3, answer="no merge")
    assert (failed.clusters_failed, failed.consolidated) == (1, [])
    await consolidated(monkeypatch, stores, org, namespace, rows=3, answer=merge_answer("k1"))

    async def _listed() -> dict[str, Any] | None:
        r = await call("consolidations.list", {"namespace": namespace})
        assert r.status_code == 200, r.text
        rows = {row["status"]: row for row in r.json()["rows"]}
        return rows if len(rows) == 2 else None

    rows = await eventually(_listed, max_wait=60, description="both runs listed")
    assert rows is not None
    assert sorted(rows["written"]["source_memory_ids"]) == sorted([ids["k2"], ids["k3"]])
    assert rows["written"]["output_memory_id"] == ids["k1"]
    assert rows["failed"]["source_memory_ids"] == []
    assert rows["failed"]["output_memory_id"] == _ZERO_UUID


async def test_a_merge_refused_as_lossy_is_in_the_ledger(
    monkeypatch: pytest.MonkeyPatch, call: Call, stores: Any, org: str, namespace: str
) -> None:
    """The sources carry a quantity the summary leaves out, so the merge guard refuses
    it. Fails when the run is recorded under a status the ledger's column does not
    hold: the insert is refused and `consolidations.list` never shows the refusal."""
    measured = {
        key: value.replace("a weekly misting", "300 ml of water a week")
        for key, value in VALUES.items()
    }
    assert measured != VALUES
    ids = await written(call, namespace, measured)
    out = await consolidated(
        monkeypatch, stores, org, namespace, rows=3, answer=merge_answer("summary")
    )
    assert (out.clusters_found, out.clusters_failed, out.clusters_refused_lossy) == (1, 1, 1)
    assert out.consolidated == []

    [run] = await run_rows(stores, org, namespace)
    lost = "merge lost distinguishing values: " + "; ".join(
        f"source[{i}] quantities: 1" for i in range(3)
    )
    assert (run["status"], run["failure_reason"]) == ("failed", lost)
    assert (run["source_memory_ids"], run["output_memory_id"]) == ([], "")
    assert run["output_memory_key"] == ""

    listed = await call("consolidations.list", {"namespace": namespace})
    assert listed.status_code == 200, listed.text
    [row] = listed.json()["rows"]
    assert (row["status"], row["failure_reason"]) == ("failed", lost)
    assert sorted(row["source_memory_keys"]) == sorted(measured)
    assert (row["cluster_size"], row["source_memory_ids"]) == (3, [])
    # the sources stay as they were
    for key, memory_id in ids.items():
        kept = await call("memory.get", {"namespace": namespace, "agent": AGENT, "memory_key": key})
        assert kept.status_code == 200, kept.text
        assert (kept.json()["memory_id"], kept.json()["value"]) == (memory_id, measured[key])
