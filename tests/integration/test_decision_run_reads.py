"""The reads that find a run's decisions, the caller's runs on a branch and a run's PRs, on
live ClickHouse, in this process.

A run's decision keys come from the run-id field rows of the decision records and those
records' states: the same keys, in the same order, as the statement that parsed every
record's JSON, without reading that JSON. A decision its run recorded that no active
record of that run holds any more (deleted) is listed as departed. The caller's runs on a
branch are their own, of that repository and branch, active or closed in the last 14
days. A run's PRs come in the order the run first linked each one.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.ch import query_tag
from server.memory.store import records
from tests.integration._in_process import stores
from tests.integration._resources import as_person, unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

REMOTE = "https://github.com/acme/run-reads.git"
ALICE, BOB = "alice@example.com", "bob@example.com"

# The statement the field-row reads replaced: it parsed every active decision record's
# JSON for its run id.
JSON_READ = """
SELECT JSONExtractString(record_json, 'run_id') AS rid, memory_key,
  max(ifNull(valid_at, created_at)) AS made
FROM loom.memory_records FINAL
WHERE org = {org:String} AND namespace = {ns:String} AND schema_name = 'decision'
  AND status = 'active' AND tombstoned_at IS NULL
  AND JSONExtractString(record_json, 'run_id') IN {rids:Array(String)}
GROUP BY rid, memory_key
ORDER BY made DESC
LIMIT 50 BY rid"""


@pytest.fixture(scope="module")
async def ch() -> AsyncIterator[Any]:
    async with stores() as client:
        yield client


@pytest.fixture
def space(ch: Any) -> dict[str, str]:
    return {"org": unique_org("run-reads"), "ns": f"team-{uuid.uuid4().hex[:8]}"}


async def _decide(s: dict[str, str], scenario: str, run_id: str, made: datetime) -> str:
    """The key of a decision recorded under `run_id` ("" for none), made at `made`."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record

    out = await handle_decision_record(
        DecisionRecordInput(
            org=s["org"],
            namespace=s["ns"],
            agent="claude",
            run_id=run_id or "-",
            category="design",
            scenario=scenario,
            reasoning=f"Because {scenario}",
            outcome=f"Settled {scenario}",
            valid_at=made,
        )
    )
    return out.memory_key


async def test_keys_for_runs_match_the_json_read(ch: Any, space: dict[str, str]) -> None:
    s, at = space, datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=1)
    r1, r2 = f"r1-{uuid.uuid4().hex[:8]}", f"r2-{uuid.uuid4().hex[:8]}"
    for i, (scenario, run_id) in enumerate(
        [("a", r1), ("b", r1), ("c", r1), ("d", r2), ("e", r2), ("f", "")]
    ):
        await _decide(s, f"Scenario {scenario}", run_id, at + timedelta(minutes=i))
    # r2 revises one of r1's: the key is r2's now.
    revised = await _decide(s, "Scenario b", r2, at + timedelta(minutes=10))

    keys = await records.decision_keys_for_runs(s["org"], s["ns"], [r1, r2], per_run=50)
    old = await ch.query_all(JSON_READ, params={**s, "rids": [r1, r2]})
    assert keys == [(str(r["rid"]), str(r["memory_key"])) for r in old]
    assert len(keys) == 5 and keys[0] == (r2, revised)
    assert await records.run_decision_keys(s["org"], s["ns"], [r1, r2], per_run=50) == (
        keys,
        [(r1, revised)],
    )


async def test_departed_keys_list_a_deleted_decision(ch: Any, space: dict[str, str]) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    s, r1 = space, f"r1-{uuid.uuid4().hex[:8]}"
    key = await _decide(s, "Which queue retries", r1, datetime.now(UTC).replace(tzinfo=None))
    await handle_memory_delete(
        MemoryDeleteInput(org=s["org"], namespace=s["ns"], agent="claude", memory_key=key)
    )
    assert await records.run_decision_keys(s["org"], s["ns"], [r1], per_run=50) == (
        [],
        [(r1, key)],
    )
    assert await records.decision_keys_for_runs(s["org"], s["ns"], [r1], per_run=50) == []


async def test_keys_for_runs_never_read_the_record_json(ch: Any, space: dict[str, str]) -> None:
    """2,000 decision records of 2 KB each, 3 of them under r1: the state read takes the
    namespace's record ids and the small columns of the granules holding a match, never
    the JSON."""
    s, r1, now = space, f"r1-{uuid.uuid4().hex[:8]}", datetime.now(UTC).replace(tzinfo=None)
    recs, fields = [], []
    for i in range(2_000):
        rec, run_id = str(uuid.uuid4()), r1 if i % 700 == 0 else f"other-{i}"
        payload = {"scenario": f"s{i}", "reasoning": "x" * 2_048, "run_id": run_id}
        recs.append(
            {
                "record_id": rec,
                "org": s["org"],
                "namespace": s["ns"],
                "schema_name": "decision",
                "memory_key": f"decision:{i:016x}",
                "identity_agent": "claude",
                "record_json": json.dumps(payload),
                "status": "active",
                "version": 1,
                "created_at": now - timedelta(seconds=i),
                "updated_at": now,
            }
        )
        fields.append(
            {
                "org": s["org"],
                "namespace": s["ns"],
                "schema_name": "decision",
                "record_id": rec,
                "field_name": "run_id",
                "field_type": "string",
                "value_string": run_id,
                "version": 1,
                "created_at": now - timedelta(seconds=i),
            }
        )
    await ch.insert("loom.memory_records", recs)
    await ch.insert("loom.memory_record_fields", fields)

    tag = f"test-run-reads-{uuid.uuid4().hex[:8]}"
    with query_tag(tag):
        keys = await records.decision_keys_for_runs(s["org"], s["ns"], [r1], per_run=50)
    assert keys == [(r1, f"decision:{i:016x}") for i in (0, 700, 1400)]

    json_bytes = (
        await ch.query_one(
            "SELECT sum(length(record_json)) AS n FROM loom.memory_records FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            params=s,
        )
    )["n"]
    for _ in range(50):
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        rows = await ch.query_all(
            "SELECT read_bytes FROM system.query_log"
            " WHERE type = 'QueryFinish' AND event_date >= yesterday()"
            " AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))"
            " AND has(tables, 'loom.memory_records')",
            params={"tag": tag, "tag_sp": f"{tag} "},
        )
        if rows:
            (row,) = rows
            assert int(row["read_bytes"]) < int(json_bytes) / 5, (row, json_bytes)
            return
        await asyncio.sleep(0.1)
    raise AssertionError("the state read is not in system.query_log")


async def _begin(s: dict[str, str], subject: str, run_id: str, branch: str) -> None:
    from server.tasks.api.models_run import RunBeginInput
    from server.tasks.app.run import handle_run_begin

    with as_person(subject, s["org"], s["ns"]):
        await handle_run_begin(
            RunBeginInput(
                org=s["org"],
                namespace=s["ns"],
                agent="claude",
                run_id=run_id,
                goal=f"Work on {branch}",
                repo=REMOTE,
                branch=branch,
            )
        )


async def test_runs_on_branch_reads_the_callers_runs_only(ch: Any, space: dict[str, str]) -> None:
    from server.code.domain.index.remote import repo_id_of
    from server.tasks.app.branch_runs import runs_on_branch
    from server.tasks.store import run_state

    s, nonce = space, uuid.uuid4().hex[:8]
    mine, theirs, other, old = (f"{name}-{nonce}" for name in ("mine", "theirs", "other", "old"))
    await _begin(s, ALICE, mine, "feat/b")
    await _begin(s, BOB, theirs, "feat/b")
    await _begin(s, ALICE, other, "feat/c")
    await _begin(s, ALICE, old, "feat/b")
    # `old` closed 15 days ago, its last activity then.
    stored = await run_state.fetch_state(ch, s["org"], s["ns"], old)
    assert stored is not None
    past = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=15)
    await run_state.insert_state(
        ch,
        {
            **stored,
            "status": "completed",
            "closed_at": past,
            "last_activity_at": past,
            "version": int(stored["version"]) + 1,
        },
    )

    with as_person(ALICE, s["org"], s["ns"]):
        found = await runs_on_branch(
            s["org"], [s["ns"]], repo_id=repo_id_of(REMOTE), branch="feat/b"
        )
    assert [(r.namespace, r.run_id) for r in found] == [(s["ns"], mine)]


async def test_prs_of_runs_orders_by_first_link(ch: Any, space: dict[str, str]) -> None:
    from server.code.app.run_links import prs_of_runs
    from server.code.domain.index.remote import repo_id_of
    from server.tasks.api.models_run import RunProgressInput
    from server.tasks.app.run_progress import handle_run_progress

    s, run_id = space, f"run-{uuid.uuid4().hex[:8]}"
    await _begin(s, ALICE, run_id, "feat/prs")
    for pr in (7, 9, 7):
        with as_person(ALICE, s["org"], s["ns"]):
            out = await handle_run_progress(
                RunProgressInput(org=s["org"], namespace=s["ns"], run_id=run_id, pr_number=pr)
            )
        assert out.skipped == [], out.skipped
        await asyncio.sleep(0.01)  # each link a millisecond apart at least

    found = await prs_of_runs(s["org"], repo_id_of(REMOTE), [(s["ns"], run_id)])
    ((t7, t9),) = [[at for _, at in links] for links in found.values()]
    assert found == {(s["ns"], run_id): [(7, t7), (9, t9)]}
    assert t7 < t9
