"""Each removal op writes one governance outbox row of its kind before it commits, in the
memory authority's store, whose `change_id` is the call's request id and whose identity
columns are the call's; none without a journal store, and none for a write that removes
nothing.

The server and this process share the deployment's settings, so the expected shape comes
from `governance_journal.outbox_store()`: ClickHouse's `loom.governance_outbox` under the
ClickHouse authority with a journal store (`document_object_store=s3`), Postgres's under
the Postgres authority (the `integration-postgres` job), and no row anywhere with no
journal store. A removal another one records names that one's kind: `conversation.delete`
the session erasure's, `tracker.source.remove` each namespace's. A delete of a source that
does not exist writes none. The outbox has no read op, so the leakage tests list no new
op."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from server.core import governance_journal
from server.core.logging_config import request_id_var
from tests.integration._in_process import stores
from tests.integration._resources import in_postgres, unique_org
from tests.integration._sources import NAME, seed_source

pytestmark = pytest.mark.asyncio

_COLUMNS = "kind, effect, filed_on, namespace, agent, user_id, session_id, body"


def _ch_rows(ch_client: Any, change_id: str) -> list[dict[str, Any]]:
    result = ch_client.query(
        f"SELECT {_COLUMNS} FROM loom.governance_outbox WHERE change_id = {{rid:String}} "
        "ORDER BY committed_at",
        parameters={"rid": change_id},
    )
    return [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]


def _pg_rows(change_id: str) -> list[dict[str, Any]]:
    found = in_postgres(
        lambda conn: conn.fetch(
            f"SELECT {_COLUMNS} FROM loom.governance_outbox WHERE change_id = $1 "
            "ORDER BY committed_at",
            change_id,
        )
    )
    return [dict(r) for r in found]


def _rows(ch_client: Any, change_id: str) -> list[dict[str, Any]]:
    if governance_journal.outbox_store() == "postgres":
        return _pg_rows(change_id)
    return _ch_rows(ch_client, change_id)


async def _recorded(ch_client: Any, change_id: str) -> list[dict[str, Any]]:
    """The outbox rows of the call `change_id` names: with a journal store, at least one,
    waited for up to 3 s (each is written before the reply; the wait covers a replica's
    catch-up); with none, [] once half a second showed no row."""
    if governance_journal.outbox_store() is None:
        await asyncio.sleep(0.5)
        assert _ch_rows(ch_client, change_id) == []
        return []
    for _ in range(30):
        if rows := _rows(ch_client, change_id):
            return rows
        await asyncio.sleep(0.1)
    raise AssertionError(f"no governance outbox row has change_id {change_id}")


def _kinds(rows: list[dict[str, Any]]) -> list[str]:
    return [r["kind"] for r in rows]


class _Api:
    """Calls to the server under test in one org and namespace, each under a request id
    of its own."""

    def __init__(self, client: httpx.AsyncClient, org: str, namespace: str) -> None:
        self.client, self.org, self.namespace = client, org, namespace

    async def ok(self, op: str, **body: Any) -> tuple[str, dict[str, Any]]:
        """The request id of the call that answered, and its answer. A call refused while
        the work of an earlier removal holds the process's long Postgres sessions (503
        OVERLOADED, retryable) is sent again under a new request id after the wait the
        refusal names, thirty sends in all."""
        sent = {"org": self.org, "namespace": self.namespace, **body}
        for _ in range(30):
            rid = uuid.uuid4().hex
            r = await self.client.post(f"/v1/{op}", json=sent, headers={"X-Request-Id": rid})
            detail = r.json().get("detail") if r.status_code == 503 else None
            if not isinstance(detail, dict) or detail.get("code") != "OVERLOADED":
                break
            await asyncio.sleep(float(detail.get("retry_after_s") or 1))
        assert r.status_code == 200, (op, r.status_code, r.text[:500])
        assert r.headers["X-Request-Id"] == rid
        return rid, r.json()


@pytest.fixture
async def api(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[_Api]:
    """An admin of a new org, who may make every removal."""
    org = unique_org("gov-outbox")
    token = mint_test_token(org=org, roles=["admin", "writer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120.0
    ) as client:
        yield _Api(client, org, f"ns-{uuid.uuid4().hex[:8]}")


async def test_memory_delete_records_the_calls_identity(api: _Api, ch_client: Any) -> None:
    who = {"agent": "planner", "user_id": "u-ana", "session_id": "s-1"}
    await api.ok("memory.set", memory_key="doomed", value={"x": 1}, **who)
    rid, _ = await api.ok("memory.delete", memory_key="doomed", **who)
    rows = await _recorded(ch_client, rid)
    if governance_journal.outbox_store() is None:
        return
    (row,) = rows
    assert (row["kind"], row["effect"], row["filed_on"], row["namespace"]) == (
        "memory.delete",
        "restrictive",
        "namespace",
        api.namespace,
    )
    assert (row["agent"], row["user_id"], row["session_id"]) == ("planner", "u-ana", "s-1")
    body = json.loads(row["body"])
    assert len(body["ids"]) == 1 and "doomed" not in row["body"]


async def test_memory_clear_records_its_filter(api: _Api, ch_client: Any) -> None:
    """A clear of every user's rows names the open axes "*", the user's and the session's,
    in its body and its identity columns alike, never "-", the value of a row with no user
    or session."""
    await api.ok("memory.set", agent="planner", memory_key="a", value="the plan for monday")
    rid, _ = await api.ok("memory.clear", agent="planner", confirm_subject="planner")
    rows = await _recorded(ch_client, rid)
    if rows:
        assert _kinds(rows) == ["memory.clear"] and "monday" not in rows[0]["body"]
        body = json.loads(rows[0]["body"])
        assert (body["agent"], body["user_id"], body["session_id"]) == ("planner", "*", "*")
        assert (rows[0]["agent"], rows[0]["user_id"], rows[0]["session_id"]) == (
            "planner",
            "*",
            "*",
        )


async def test_knowledge_bulk_delete_records_the_addresses(api: _Api, ch_client: Any) -> None:
    uris = [f"doc://notes-{n}.md" for n in range(2)]
    for uri in uris:
        await api.ok("knowledge.add", source_uri=uri, title=uri, content=f"Launch notes {uri}.")
    rid, _ = await api.ok("knowledge.bulk_delete", source_uris=uris)
    rows = await _recorded(ch_client, rid)
    if rows:
        assert _kinds(rows) == ["knowledge.bulk_delete"]
        assert len(json.loads(rows[0]["body"])["addresses"]) == 2
        assert "notes-" not in rows[0]["body"]


async def test_knowledge_delete_records_only_a_source_it_finds(api: _Api, ch_client: Any) -> None:
    missing, answer = await api.ok("knowledge.delete", source_uri="doc://never-added.md")
    assert answer["deleted"] is False
    uri = "doc://launch-notes.md"
    await api.ok("knowledge.add", source_uri=uri, title="Launch", content="Launch notes.")
    rid, answer = await api.ok("knowledge.delete", source_uri=uri)
    assert answer["deleted"] is True
    rows = await _recorded(ch_client, rid)
    if rows:
        assert _kinds(rows) == ["knowledge.delete"] and "launch-notes" not in rows[0]["body"]
        assert _rows(ch_client, missing) == []


async def test_memory_demote_records_the_shared_key(api: _Api, ch_client: Any) -> None:
    await api.ok(
        "memory.set",
        agent="planner",
        memory_key="lesson",
        value={"pattern": "guard nullable values with an explicit check"},
        memory_type="semantic",
    )
    await api.ok("memory.promote", agent="planner", memory_key="lesson", rationale="seen twice")
    rid, answer = await api.ok("memory.demote", memory_key="lesson", rationale="retired")
    assert answer["demoted"] is True
    rows = await _recorded(ch_client, rid)
    if rows:
        assert _kinds(rows) == ["memory.demote"]
        assert json.loads(rows[0]["body"]) == {"memory_keys": ["lesson"]}
        assert "nullable" not in rows[0]["body"]


async def test_working_memory_delete(api: _Api, ch_client: Any) -> None:
    who = {"agent": "planner", "session_id": "s-1"}
    await api.ok("working_memory.set", block_key="todo", content="call the vendor", **who)
    rid, _ = await api.ok("working_memory.delete", block_key="todo", **who)
    rows = await _recorded(ch_client, rid)
    if rows:
        assert _kinds(rows) == ["working_memory.delete"] and "vendor" not in rows[0]["body"]


async def test_session_brief_delete(api: _Api, ch_client: Any) -> None:
    brief = {"agent": "planner", "brief_key": "brief-a"}
    await api.ok("session.brief_save", sections={"goal": "the plan for the week"}, **brief)
    rid, _ = await api.ok("session.brief_delete", **brief)
    rows = await _recorded(ch_client, rid)
    if rows:
        assert _kinds(rows) == ["session.brief_delete"] and "the plan" not in rows[0]["body"]


async def test_conversation_delete_is_recorded_by_its_session_erasure(
    api: _Api, ch_client: Any
) -> None:
    await api.ok("conversation.set_logging", enabled=True)
    session = f"sess-{uuid.uuid4().hex[:8]}"
    turn = {"msg_id": uuid.uuid4().hex, "role": "user", "content": "book the venue"}
    await api.ok("conversation.append", agent="planner", thread_id=session, **turn)
    rid, _ = await api.ok(
        "conversation.delete", agent="planner", thread_id=session, confirm_thread_id=session
    )
    rows = await _recorded(ch_client, rid)
    if rows:
        assert _kinds(rows) == ["erasure.request"] and "venue" not in rows[0]["body"]


async def test_knowledge_source_remove(api: _Api, ch_client: Any) -> None:
    seed_source(ch_client, api.org, api.namespace)
    rid, _ = await api.ok("knowledge.source.remove", name=NAME, confirm=NAME)
    rows = await _recorded(ch_client, rid)
    if rows:
        # With the record of the registry row's fields it changed.
        assert sorted(_kinds(rows)) == ["knowledge.source.remove", "knowledge_sources"]


async def test_namespace_delete(api: _Api, ch_client: Any) -> None:
    await api.ok("namespace.register", owner_email="alice@example.com")
    rid, answer = await api.ok("namespace.delete")
    assert answer["deleted"] is True
    rows = await _recorded(ch_client, rid)
    if rows:
        # With the record of the directory row's fields it changed.
        assert sorted(_kinds(rows)) == ["namespace.delete", "namespaces"]
        assert {r["namespace"] for r in rows} == {api.namespace}


async def test_collection_delete(api: _Api, ch_client: Any) -> None:
    api.namespace = f"col-{uuid.uuid4().hex[:8]}"
    await api.ok("collection.create", title="Launch plans")
    rid, answer = await api.ok("collection.delete")
    assert answer["deleted"] is True
    rows = await _recorded(ch_client, rid)
    if rows:
        assert "collection.delete" in _kinds(rows)


async def _register_branch(org: str, namespace: str, repo: str) -> None:
    from server.code.app.index import repo_registry

    async with stores():
        await repo_registry.insert_entry(
            org=org,
            namespace=namespace,
            repo=repo,
            branch=namespace.rsplit("-", 1)[-1],
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            created_by="member",
        )


async def test_code_repo_remove(api: _Api, ch_client: Any) -> None:
    api.namespace = f"code-gov-{uuid.uuid4().hex[:6]}"
    await _register_branch(api.org, api.namespace, f"acme/{api.namespace}")
    rid, _ = await api.ok("code.repo.remove", confirm=api.namespace)
    rows = await _recorded(ch_client, rid)
    if rows:
        # The namespace's erasure records its own removal under the same request.
        assert _kinds(rows)[0] == "code.repo.remove"


async def test_code_repo_remove_all(api: _Api, ch_client: Any) -> None:
    tag, repo = uuid.uuid4().hex[:6], f"acme/widgets-{uuid.uuid4().hex[:6]}"
    branches = [f"code-gov-{tag}-main", f"code-gov-{tag}-next"]
    for ns in branches:
        await _register_branch(api.org, ns, repo)
    api.namespace = branches[0]
    rid, answer = await api.ok("code.repo.remove_all", confirm=repo, namespaces=branches)
    assert sorted(r["namespace"] for r in answer["removed"]) == branches
    rows = await _recorded(ch_client, rid)
    if rows:
        assert _kinds(rows)[0] == "code.repo.remove_all"
        # One record per branch, each written once that branch's checks passed.
        mine = [json.loads(r["body"]) for r in rows if r["kind"] == "code.repo.remove_all"]
        assert sorted(b["namespace"] for b in mine) == branches


async def test_tracker_source_remove_is_recorded_by_each_namespace(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In this process, as the op's handler: the server takes tracker sources only with
    self-service on, which the suite's server leaves off."""
    from server.settings import settings
    from server.tracker.api.models import TrackerSourceRemoveInput
    from server.tracker.app import registry_sources
    from server.tracker.app.sources import handle_tracker_source_remove
    from server.tracker.domain.sources import DbSource

    org, ns = unique_org("gov-tracker"), f"tracker-{uuid.uuid4().hex[:6]}"
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    rid = uuid.uuid4().hex
    token = request_id_var.set(rid)
    try:
        async with stores():
            await registry_sources.insert_source(
                DbSource(
                    org=org,
                    name="widgets",
                    host="tracker.example.com",
                    port=8443,
                    secure=True,
                    database="records",
                    user="loom_ro",
                    password="example-password",
                    namespaces={ns: {"repos": [], "restricted": False, "join_policy": ""}},
                    created_by="member",
                )
            )
            out = await handle_tracker_source_remove(
                TrackerSourceRemoveInput(org=org, name="widgets", confirm="widgets")
            )
    finally:
        request_id_var.reset(token)
        registry_sources.reset_for_tests()
    assert out.deactivated
    rows = await _recorded(ch_client, rid)
    if rows:
        assert [(r["kind"], r["namespace"]) for r in rows] == [("namespace.delete", ns)]


async def test_a_write_that_removes_nothing_records_nothing(api: _Api, ch_client: Any) -> None:
    await api.ok("memory.set", agent="planner", memory_key="kept", value={"x": 1})
    rid, _ = await api.ok("memory.set", agent="planner", memory_key="kept", value={"x": 2})
    await asyncio.sleep(0.5)
    assert _rows(ch_client, rid) == []


async def test_the_retired_purge_pass_writes_no_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a journal store on in this process, a pass of the retired-version purge, a
    housekeeping delete, writes no outbox row."""
    from server.core.store import governance_outbox
    from server.knowledge.workers import retired_purge
    from server.settings import settings

    written: list[Any] = []

    async def insert(rows: list[dict[str, Any]], **_k: Any) -> None:
        written.extend(rows)

    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(governance_outbox, "insert_ch", insert)
    monkeypatch.setattr(governance_outbox, "insert_pg", insert)
    async with stores():
        await retired_purge.run_pass()
    assert written == []
