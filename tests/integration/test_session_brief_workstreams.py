"""Workstream briefs against a live server.

Saves from two branches revise one workstream brief, and its read lists both. A
person's close holds through a later automatic save from a session bound to it, and
naming the workstream reopens it. A second `work new` of a name answers 409. MCP refuses
the close and writes nothing, and a deleted and recreated name reads open. The close's
p50 and p99 are held to its budget, with the statements each call ran. Needs
LOOM_BASE_URL (skips otherwise).
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
import pytest

from tests.integration._op_timing import count, statements_by_call, time_op
from tests.integration._resources import unique_org

NS = "coding"
AGENT = "claude-code"


@dataclass
class _Desk:
    """A writer's token on `NS` of a fresh org, an admin's for the recording switch, and
    a client for the server."""

    c: httpx.AsyncClient
    org: str
    tok: str
    admin: str

    def body(self, **extra: Any) -> dict[str, Any]:
        return {"org": self.org, "namespace": NS, "agent": AGENT, **extra}

    async def post(self, op: str, **extra: Any) -> httpx.Response:
        return await self.c.post(
            f"/v1/{op}", json=self.body(**extra), headers={"Authorization": f"Bearer {self.tok}"}
        )

    async def call(self, op: str, **extra: Any) -> dict[str, Any]:
        r = await self.post(op, **extra)
        assert r.status_code == 200, (op, r.status_code, r.text[:400])
        return dict(r.json())

    async def save(self, key: str, branch: str, status: str, **extra: Any) -> dict[str, Any]:
        """A manual save of `key` from `branch` that changes the brief's status."""
        extra.setdefault("repo", "org/app")
        saved = await self.call(
            "session.brief_save",
            brief_key=key,
            branch=branch,
            trigger="manual",
            sections={"goal": "ship the importer", "status": status},
            **extra,
        )
        assert saved["changed"], saved
        return saved

    async def close(self, key: str, state: str = "closed") -> dict[str, Any]:
        return await self.call("session.brief_close", brief_key=key, state=state)

    async def get(self, key: str) -> dict[str, Any]:
        got = await self.call("session.brief_get", brief_key=key)
        assert got["found"], got
        return got

    async def mcp_op(self, op: str, **arguments: Any) -> dict[str, Any]:
        """`op` through the MCP `loom_op` tool."""
        r = await self.c.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "loom_op",
                    "arguments": {"op": op, "arguments": {"namespace": NS, **arguments}},
                },
            },
            headers={
                "Authorization": f"Bearer {self.tok}",
                "Mcp-Session-Id": uuid.uuid4().hex,
                "Accept": "application/json, text/event-stream",
            },
        )
        assert r.status_code == 200, r.text[:400]
        return dict(r.json()["result"])


@pytest.fixture
async def desk(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[_Desk]:
    org = unique_org("workstreams")

    def token(subject: str, role: str) -> str:
        return mint_test_token(
            org=org, namespaces=[NS], roles=[role], subject=subject, is_service_account=False
        )

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        yield _Desk(c, org, token("dev@loom.test", "writer"), token("lead@loom.test", "admin"))


def _work(label: str) -> tuple[str, str]:
    """A fresh workstream name and its brief key."""
    name = f"{label}-{uuid.uuid4().hex[:6]}"
    return name, f"work/{name}"


def _marks(ch_client: Any, org: str) -> int:
    return int(
        ch_client.query(
            "SELECT count() FROM loom.session_brief_marks WHERE org = {org:String}",
            parameters={"org": org},
        ).result_rows[0][0]
    )


@pytest.mark.asyncio
async def test_two_branches_revise_one_workstream_brief_listing_both(desk: _Desk) -> None:
    name, key = _work("importer")
    await desk.save(key, "feat/parser", "parser first")
    await desk.save(key, "feat/writer", "writer next")
    # A detached checkout names no branch.
    await desk.save(key, "HEAD", "bisecting")

    got = await desk.get(key)
    assert got["revision"] == 3, got
    assert (got["branches"], got["repos"]) == (["feat/parser", "feat/writer"], ["org/app"])
    assert got["closed_at"] is None and got["closed_by"] == ""
    assert got["rendered"].startswith(f"Workstream {name}; branches: feat/parser, feat/writer.\n")

    await desk.save(key, "feat/writer", "the library half", repo="org/lib")
    got = await desk.get(key)
    assert got["repos"] == ["org/app", "org/lib"], got
    assert got["rendered"].startswith(
        f"Workstream {name}; branches: feat/parser, feat/writer; repositories: org/app, org/lib.\n"
    )


@pytest.mark.asyncio
async def test_close_then_a_bound_save_keeps_it_closed(desk: _Desk, ch_client: Any) -> None:
    name, key = _work("closing")
    await desk.save(key, "feat/close", "almost done")
    closed = await desk.close(key)
    assert (closed["brief_key"], closed["state"]) == (key, "closed"), closed
    at = datetime.fromisoformat(closed["at"]).replace(tzinfo=None)
    [mark] = ch_client.query(
        "SELECT * FROM loom.session_brief_marks FINAL WHERE org = {org:String}",
        parameters={"org": desk.org},
    ).named_results()
    assert mark == {
        "org": desk.org,
        "namespace": NS,
        "brief_key": key,
        "state": "closed",
        "actor": closed["by"],
        "agent": AGENT,
        "user_id": "-",
        "session_id": "-",
        "at": at,
        "version": mark["version"],
    }
    assert closed["by"].startswith("human:") and mark["version"] > 0, mark

    # An automatic save follows the namespace's recording switch, off in a fresh one.
    r = await desk.c.post(
        "/v1/conversation.set_logging",
        json={"org": desk.org, "namespace": NS, "enabled": True},
        headers={"Authorization": f"Bearer {desk.admin}"},
    )
    assert r.status_code == 200, r.text[:400]
    later = await desk.call(
        "session.brief_save",
        brief_key=key,
        session_id="s-bound",
        branch="feat/close",
        trigger="precompact",
        events=[{"kind": "assistant", "text": "Wrote the release note."}],
        event_cursor="12",
        use_llm=False,
    )
    assert later["changed"] and later["revision"] == 2, later

    got = await desk.get(key)
    assert got["revision"] == 2, got
    assert (got["closed_at"], got["closed_by"]) == (closed["at"], closed["by"]), got
    assert got["rendered"].startswith(f"Workstream {name} (closed); branches: feat/close.\n")


@pytest.mark.asyncio
async def test_naming_it_reopens_it(desk: _Desk) -> None:
    name, key = _work("reopen")
    await desk.save(key, "feat/reopen", "paused")
    await desk.close(key)
    assert (await desk.get(key))["closed_at"] is not None

    opened = await desk.close(key, "open")
    assert opened["state"] == "open", opened
    got = await desk.get(key)
    assert got["closed_at"] is None and got["closed_by"] == "", got
    assert got["rendered"].startswith(f"Workstream {name}; branches: feat/reopen.\n")


@pytest.mark.asyncio
async def test_work_new_on_an_existing_name_answers_409(desk: _Desk) -> None:
    _, key = _work("taken")
    first = await desk.save(key, "feat/one", "started", if_revision=0)
    assert first["revision"] == 1, first

    async def new_again() -> None:
        r = await desk.post(
            "session.brief_save",
            brief_key=key,
            branch="feat/two",
            trigger="manual",
            sections={"goal": "another importer"},
            if_revision=0,
        )
        assert r.status_code == 409, r.text[:400]
        detail = r.json()["detail"]
        assert (detail["code"], detail["revision"]) == ("BRIEF_REVISION_MISMATCH", 1), detail

    await new_again()
    # A closed workstream keeps its name.
    await desk.close(key)
    await new_again()
    got = await desk.get(key)
    assert got["revision"] == 1 and got["closed_at"] is not None, got


@pytest.mark.asyncio
async def test_mcp_refuses_close(desk: _Desk, ch_client: Any) -> None:
    _, key = _work("agent")
    await desk.save(key, "feat/agent", "in progress")

    refused = await desk.mcp_op("session.brief_close", agent=AGENT, brief_key=key, state="closed")
    assert refused.get("isError") is True, refused
    body = refused["structuredContent"]
    assert body["code"] == "OP_NOT_ON_MCP" and "loom: work close" in body["instead"], body

    assert (await desk.get(key))["closed_at"] is None
    assert _marks(ch_client, desk.org) == 0


@pytest.mark.asyncio
async def test_a_deleted_and_recreated_name_reads_open(desk: _Desk, ch_client: Any) -> None:
    name, key = _work("again")
    await desk.save(key, "feat/old", "first try")
    await desk.close(key)
    gone = await desk.call("session.brief_delete", brief_key=key)
    assert gone["deleted"], gone

    await desk.save(key, "feat/new", "second try")
    # Copy the tombstone's revision restamped with the new head's created_at, as a delete
    # and a re-create in one millisecond store it. The revisions are a plain MergeTree, so
    # no merge removes the row copied, and the head is left as it is.
    ch_client.command(
        """
        INSERT INTO loom.session_brief_revisions
        SELECT * REPLACE (
            (SELECT created_at FROM loom.session_briefs FINAL
             WHERE org = {org:String} AND namespace = {ns:String} AND brief_key = {key:String}
            ) AS updated_at)
        FROM loom.session_brief_revisions
        WHERE org = {org:String} AND namespace = {ns:String} AND brief_key = {key:String}
          AND tombstoned_at IS NOT NULL
        """,
        parameters={"org": desk.org, "ns": NS, "key": key},
    )
    got = await desk.get(key)
    assert got["closed_at"] is None and got["closed_by"] == "", got
    # The deleted brief's branches are not the new one's.
    assert got["branches"] == ["feat/new"], got
    assert got["rendered"].startswith(f"Workstream {name}; branches: feat/new.\n")


@pytest.mark.asyncio
async def test_close_refuses_another_brief_and_a_missing_one(desk: _Desk) -> None:
    await desk.save("auto/app/main", "main", "not a workstream")
    r = await desk.post("session.brief_close", brief_key="auto/app/main", state="closed")
    assert r.status_code == 422, r.text[:400]
    assert r.json()["detail"]["code"] == "NOT_A_WORKSTREAM", r.text[:400]

    _, missing = _work("missing")
    r = await desk.post("session.brief_close", brief_key=missing, state="closed")
    assert r.status_code == 404, r.text[:400]


@pytest.mark.slow
@pytest.mark.asyncio
async def test_brief_close_within_its_budget(desk: _Desk, ch_client: Any) -> None:
    """The close and the get of a workstream brief, timed one call at a time: each p99
    within its budget times the deployment's multiplier, and each close reads the brief
    and the fleet once and writes one mark."""
    from server.settings import settings
    from server.settings.catalog import OP_BUDGETS_P99_MS

    _, key = _work("budget")
    await desk.call(
        "session.brief_save", brief_key=key, trigger="manual", sections={"goal": "timing"}
    )

    timed = {
        "session.brief_close": await time_op(
            desk.c,
            desk.tok,
            "session.brief_close",
            lambda n: desk.body(brief_key=key, state=("closed", "open")[n % 2]),
        ),
        "session.brief_get": await time_op(
            desk.c, desk.tok, "session.brief_get", lambda n: desk.body(brief_key=key)
        ),
    }
    calls = {op: statements_by_call(ch_client, op, t.request_ids) for op, t in timed.items()}
    for op, t in timed.items():
        n = Counter(len(stmts) for stmts in calls[op].values()).most_common(1)[0][0]
        print(f"{op} p50 {t.p50_ms:.1f} p99 {t.p99_ms:.1f} statements per call {n}")

    for op, t in timed.items():
        budget = OP_BUDGETS_P99_MS[op] * settings.latency_budget_multiplier
        assert t.p99_ms <= budget, (op, t.p99_ms, budget)
    for rid, stmts in calls["session.brief_close"].items():
        kinds = [(s.kind, sorted(s.tables)) for s in stmts]
        assert count(stmts, "Select", "loom.session_briefs") == 1, (rid, kinds)
        assert count(stmts, "Select", "loom.instances") == 1, (rid, kinds)
        assert count(stmts, "Insert", "loom.session_brief_marks") == 1, (rid, kinds)
