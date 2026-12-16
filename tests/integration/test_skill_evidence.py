"""A skill draft names the runs and memories it was built from, against a running
server: a publish is refused once a cited row is gone, and passes while it exists.

These tests fail when a publish lands after a cited memory or run was deleted or
erased, when the refusal writes a `publish` row or an audit row, when a memory a
consolidation merged reads as gone, when a merged memory that was restored and deleted
again, a deleted summary or a merge with no ledger row reads as existing, when a publish
that starts after a delete was answered reads the row as live, when the reviewer needs a
grant on a cited namespace, or when an erasure of a cited row deletes a skill row.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL, LOOM_CH_*).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx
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
from tests.integration._skills import folder

UNAVAILABLE = "evidence_unavailable"


@dataclass
class _Bench:
    """One org: the namespace that holds the skill, the namespace that holds the rows a
    draft cites, and the callers. The author writes both namespaces; the reviewer
    administers the skill's namespace alone."""

    org: str
    home: str
    cited: str
    author: Call
    reviewer: Call
    boss: Call
    name: str

    async def ok(self, call: Call, op: str, **body: Any) -> dict[str, Any]:
        r = await call(op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    async def memory(self, key: str = "k", value: str = "the east gate opens at eight") -> str:
        """A memory of the cited namespace; its id."""
        ids = await written(self.author, self.cited, {key: value})
        return ids[key]

    async def run(self) -> str:
        """A run of the cited namespace; its id."""
        body = {"namespace": self.cited, "agent": AGENT, "goal": "answer a ticket"}
        return str((await self.ok(self.author, "run.begin", **body))["run_id"])

    async def save(self, evidence: list[dict[str, str]], **fields: Any) -> dict[str, Any]:
        """The draft saved with `evidence`: its `revision` and `content_sha256`."""
        body = {"namespace": self.home, "files": folder(self.name), **fields}
        saved = await self.ok(self.author, "skill.save", evidence=evidence, **body)
        assert saved["written"], saved
        return saved

    async def publish(self, saved: dict[str, Any]) -> httpx.Response:
        return await self.reviewer(
            "skill.decide",
            {
                "namespace": self.home,
                "name": self.name,
                "decision": "publish",
                "revision": saved["revision"],
                "approved_sha256": saved["content_sha256"],
            },
        )

    async def refused(self, saved: dict[str, Any], positions: list[int]) -> dict[str, Any]:
        """The publish of `saved` is the 409 that names `positions` and no entry."""
        r = await self.publish(saved)
        assert r.status_code == 409, r.text
        detail: dict[str, Any] = r.json()["detail"]
        assert detail["code"] == "PRECONDITION_FAILED"
        assert (detail["reason"], detail["positions"]) == (UNAVAILABLE, positions)
        assert detail["contributors"] == ["sa:skill-author"]
        assert self.cited not in r.text
        return detail

    def memory_entry(self, memory_id: str) -> dict[str, str]:
        return {"kind": "memory", "namespace": self.cited, "id": memory_id}

    def run_entry(self, run_id: str) -> dict[str, str]:
        return {"kind": "run", "namespace": self.cited, "id": run_id}

    def acts(self, ch_client: Any) -> list[tuple[str, int]]:
        """The skill's rows as stored: `(act, revision)` by `seq`."""
        found = ch_client.query(
            "SELECT act, revision FROM loom.skills WHERE org = {org:String} "
            "AND namespace = {ns:String} AND name = {name:String} ORDER BY seq, act",
            parameters={"org": self.org, "ns": self.home, "name": self.name},
        )
        return [(str(act), int(revision)) for act, revision in found.result_rows]

    def origin(self, ch_client: Any, revision: int) -> dict[str, Any]:
        found = ch_client.query(
            "SELECT origin FROM loom.skills WHERE org = {org:String} AND namespace = {ns:String} "
            "AND name = {name:String} AND act = 'save' AND revision = {revision:UInt32}",
            parameters={"org": self.org, "ns": self.home, "name": self.name, "revision": revision},
        )
        stored: dict[str, Any] = json.loads(found.result_rows[0][0])
        return stored

    def decisions(self, ch_client: Any) -> list[str]:
        """The decisions the audit log holds of the skill's namespace, in order."""
        found = ch_client.query(
            "SELECT subject FROM loom.audit_log WHERE org = {org:String} "
            "AND namespace = {ns:String} AND event_type = 'skill.decide' ORDER BY ts, row_hash",
            parameters={"org": self.org, "ns": self.home},
        )
        return [str(json.loads(subject)["decision"]) for (subject,) in found.result_rows]


@pytest.fixture
def bench(control_plane_url: str) -> _Bench:
    from server.auth.jwt import mint_token

    org, tag = unique_org("skill-evidence"), uuid.uuid4().hex[:8]
    home, cited = f"skills-{tag}", f"journal-{tag}"

    def token(subject: str, namespaces: list[str], roles: list[str], **claims: Any) -> Call:
        minted = mint_token(
            subject=subject, org=org, namespaces=namespaces, roles=roles, ttl_seconds=900, **claims
        )
        return caller(control_plane_url, minted, org)

    return _Bench(
        org=org,
        home=home,
        cited=cited,
        author=token("sa:skill-author", [home, cited], ["writer"]),
        reviewer=token("reviewer@example.test", [home], ["admin"], is_service_account=False),
        boss=token("sa:boss", ["*"], ["org_admin"]),
        name=f"deploy-notes-{tag}",
    )


@pytest.fixture
async def stores(control_plane_url: str) -> AsyncIterator[Any]:
    async with process_stores(control_plane_url) as ch:
        yield ch


async def _delete(bench: _Bench, key: str) -> None:
    await bench.ok(
        bench.author, "memory.delete", namespace=bench.cited, agent=AGENT, memory_key=key
    )


async def test_publish_is_refused_after_a_cited_memory_is_deleted(
    bench: _Bench, ch_client: Any
) -> None:
    """Fails if a `publish` row or an audit row of a publish is written for a revision
    whose cited memory was deleted, if the stored evidence holds more than ids, or if the
    same text saved without the entry is not a revision that publishes."""
    memory_id = await bench.memory()
    saved = await bench.save([bench.memory_entry(memory_id.upper())], note="from the journal")
    # The id in its canonical form, and nothing of the row but its id.
    assert bench.origin(ch_client, 1) == {"evidence": [bench.memory_entry(memory_id)]}
    await _delete(bench, "k")

    detail = await bench.refused(saved, [1])
    assert memory_id not in json.dumps(detail)
    assert detail["message"] == (
        "This revision names evidence that no longer exists (entry 1). Whoever saved it "
        "could read every entry then. Ask a contributor (sa:skill-author) to save the "
        "revision again without that evidence, then publish the new revision."
    )
    assert bench.acts(ch_client) == [("save", 1)]
    assert bench.decisions(ch_client) == []

    # A retry of the save that named the deleted row is refused as any save that names it.
    retry = await bench.ok(
        bench.author,
        "skill.save",
        namespace=bench.home,
        files=folder(bench.name, "Another body."),
        expected_revision=1,
        evidence=[bench.memory_entry(memory_id)],
    )
    assert (retry["written"], retry["revision"]) == (False, 0)
    assert [r["code"] for r in retry["refusals"]] == ["evidence_unreadable"]

    # The way out: the same text without the entry is the next revision, and publishes.
    again = await bench.save([], expected_revision=1)
    assert (again["revision"], again["content_sha256"]) == (2, saved["content_sha256"])
    assert bench.origin(ch_client, 2) == {}
    published = await bench.publish(again)
    assert published.status_code == 200, published.text
    assert published.json()["published_revision"] == 2
    assert bench.acts(ch_client) == [("save", 1), ("save", 2), ("publish", 2)]
    assert bench.decisions(ch_client) == ["publish"]


async def test_publish_is_refused_after_a_cited_run_is_deleted(
    bench: _Bench, ch_client: Any
) -> None:
    """No op deletes one run, so the run's rows leave through an erasure of its
    namespace. Fails if the revision publishes once the run ledger holds no row of the
    run, or if a run that exists blocks it."""
    kept, erased = await bench.run(), await bench.run()
    saved = await bench.save([bench.run_entry(kept), bench.run_entry(erased)])
    # Both exist: a second draft that names them publishes.
    other = replace(bench, name=f"other-{uuid.uuid4().hex[:6]}")
    first = await other.save([other.run_entry(kept)])
    assert (await other.publish(first)).status_code == 200

    done = await bench.ok(
        bench.boss,
        "erasure.request",
        scope_type="namespace",
        scope_value=bench.cited,
        requester="t",
    )
    assert done["status"] == "completed", done
    detail = await bench.refused(saved, [1, 2])
    assert kept not in json.dumps(detail) and erased not in json.dumps(detail)
    assert bench.acts(ch_client) == [("save", 1)]


async def test_publish_passes_after_a_cited_memory_is_consolidated(
    monkeypatch: pytest.MonkeyPatch, bench: _Bench, stores: Any, ch_client: Any
) -> None:
    """Fails if a memory a consolidation merged into a summary reads as gone: the draft
    that cites it publishes once the run's ledger row, written without waiting, is there."""
    ids = await written(bench.author, bench.cited, VALUES)
    saved = await bench.save([bench.memory_entry(ids["k1"]), bench.memory_entry(ids["k3"])])
    out = await consolidated(
        monkeypatch, stores, bench.org, bench.cited, rows=3, answer=merge_answer("summary")
    )
    assert len(out.consolidated) == 1, out
    [run] = await run_rows(stores, bench.org, bench.cited)
    assert sorted(run["source_memory_ids"]) == sorted(ids.values())
    published = await bench.publish(saved)
    assert published.status_code == 200, published.text
    assert bench.acts(ch_client) == [("save", 1), ("publish", 1)]


async def test_publish_is_refused_after_a_left_live_member_is_deleted(
    monkeypatch: pytest.MonkeyPatch, bench: _Bench, stores: Any, ch_client: Any
) -> None:
    """A merge into a member's key leaves that member live as the summary. Fails if a
    draft that cites it, or a memory merged into it, still publishes after its writer
    deleted it."""
    ids = await written(bench.author, bench.cited, VALUES)
    saved = await bench.save([bench.memory_entry(ids["k2"]), bench.memory_entry(ids["k1"])])
    out = await consolidated(
        monkeypatch, stores, bench.org, bench.cited, rows=3, answer=merge_answer("k2")
    )
    assert [r.canonical_key for r in out.consolidated] == ["k2"], out
    await run_rows(stores, bench.org, bench.cited)
    await _delete(bench, "k2")
    await bench.refused(saved, [1, 2])
    assert bench.acts(ch_client) == [("save", 1)]


async def test_publish_is_refused_after_a_merged_memory_is_restored_and_deleted(
    monkeypatch: pytest.MonkeyPatch, bench: _Bench, stores: Any, ch_client: Any
) -> None:
    """Fails if a merged memory its writer restored and deleted again reads as merged:
    its later tombstone is not the run's, though the summary lives."""
    ids = await written(bench.author, bench.cited, VALUES)
    saved = await bench.save([bench.memory_entry(ids["k1"]), bench.memory_entry(ids["k2"])])
    await consolidated(
        monkeypatch, stores, bench.org, bench.cited, rows=3, answer=merge_answer("summary")
    )
    [run] = await run_rows(stores, bench.org, bench.cited)
    # A tombstone in the run's own second would equal the run's time: wait it out.
    ran_at = to_naive_utc_second(run["ran_at"])

    async def _a_later_second() -> bool:
        return to_naive_utc_second(datetime.now(UTC)) > ran_at

    await eventually(_a_later_second, max_wait=5, description="the run's second to pass")
    restored = await bench.ok(
        bench.author, "memory.restore", namespace=bench.cited, agent=AGENT, memory_key="k1"
    )
    assert restored["restored"], restored
    await _delete(bench, "k1")
    await bench.refused(saved, [1])
    assert bench.acts(ch_client) == [("save", 1)]


async def test_publish_is_refused_when_the_ledger_row_is_missing(
    monkeypatch: pytest.MonkeyPatch, bench: _Bench, stores: Any, ch_client: Any
) -> None:
    """Fails if a merged memory reads as existing with no ledger row that proves the
    merge retired it: a delete nothing explains is a delete."""
    from server.memory.app import consolidate

    async def _lost(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(consolidate, "_record_consolidation_run", _lost)
    ids = await written(bench.author, bench.cited, VALUES)
    saved = await bench.save([bench.memory_entry(ids["k1"])])
    out = await consolidated(
        monkeypatch, stores, bench.org, bench.cited, rows=3, answer=merge_answer("summary")
    )
    assert len(out.consolidated) == 1, out
    await bench.refused(saved, [1])
    assert bench.acts(ch_client) == [("save", 1)]


async def test_a_publish_that_starts_after_the_delete_was_answered_is_refused(
    bench: _Bench, ch_client: Any
) -> None:
    """The delete and the publish go over two connections, the publish sent once the
    delete was answered. Fails if any publish reads a head from before the delete."""
    rounds = 4
    for n in range(rounds):
        draft = replace(bench, name=f"{bench.name}-{n}")
        key = f"k{n}"
        memory_id = await draft.memory(key, f"the east gate opens at {n + 6}")
        saved = await draft.save([draft.memory_entry(memory_id)])
        await _delete(draft, key)
        await draft.refused(saved, [1])
        assert draft.acts(ch_client) == [("save", 1)]
    assert bench.decisions(ch_client) == []


async def test_reviewer_without_a_grant_on_the_entry_namespace_publishes(
    bench: _Bench, ch_client: Any
) -> None:
    """The server reads the evidence with its own reach. Fails if a reviewer who
    administers the skill's namespace alone is refused, or reads the cited namespace."""
    memory_id, run_id = await bench.memory(), await bench.run()
    saved = await bench.save([bench.memory_entry(memory_id), bench.run_entry(run_id)])
    # The reviewer reads nothing of the cited namespace.
    read = await bench.reviewer("memory.get_by_id", {"memory_id": memory_id})
    assert read.status_code != 200 or not read.json().get("found"), read.text
    published = await bench.publish(saved)
    assert published.status_code == 200, published.text
    assert bench.acts(ch_client) == [("save", 1), ("publish", 1)]


async def test_erasing_the_cited_namespace_blocks_the_draft(bench: _Bench, ch_client: Any) -> None:
    """Fails if a draft publishes after the namespace of its cited memory was erased,
    or if that erasure deletes a row of the skill, which lives in another namespace."""
    memory_id = await bench.memory()
    saved = await bench.save([bench.memory_entry(memory_id)])
    done = await bench.ok(
        bench.boss,
        "erasure.request",
        scope_type="namespace",
        scope_value=bench.cited,
        requester="t",
    )
    assert done["status"] == "completed", done
    await bench.refused(saved, [1])
    assert bench.acts(ch_client) == [("save", 1)]
    # The ids stay in the row and resolve to nothing.
    assert bench.origin(ch_client, 1) == {"evidence": [bench.memory_entry(memory_id)]}


async def test_a_users_erasure_of_the_cited_memory_blocks_the_draft_and_leaves_the_skill_row(
    bench: _Bench, ch_client: Any
) -> None:
    """Fails if a draft publishes after the user whose memory it cites was erased, or
    if the user's erasure deletes the skill's row: a skill is filed under no user."""
    user = f"u-{uuid.uuid4().hex[:8]}"
    r = await bench.author(
        "memory.set",
        {
            "namespace": bench.cited,
            "agent": AGENT,
            "user_id": user,
            "memory_key": "k",
            "memory_type": "semantic",
            "value": "this user prefers the east gate",
        },
    )
    assert r.status_code == 200, r.text
    memory_id = r.json()["memory_id"]
    saved = await bench.save([bench.memory_entry(memory_id)])
    done = await bench.ok(
        bench.boss, "erasure.request", scope_type="user_id", scope_value=user, requester="t"
    )
    assert done["status"] == "completed", done
    await bench.refused(saved, [1])
    assert bench.acts(ch_client) == [("save", 1)]
