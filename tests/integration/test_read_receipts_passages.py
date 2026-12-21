"""Read receipts of the document passages a packed answer shows.

`context.pack` and `memory.stack` receipt each passage their text prints, and `memory.ask`
and `memory.brief` each passage of the block the model was given: one row a passage, with
the revision the document held, filed under the namespace that holds the document and
under the answer's own request, run and reader. A passage the answer dropped has no row,
a passage is never a served memory, a request that reads a mirrored source writes its
rows to the private store with no content hash, and the record's erasure steps remove
the rows.

The org is fresh and holds no mirrored source, so no request here is marked except the
one the mirror test makes on purpose.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import eventually, overrides_adopted  # noqa: E402
from tests.integration._resources import past_rate_limit, unique_org  # noqa: E402
from tests.integration.test_read_receipts import (  # noqa: E402
    _landed,
    _read,
    _receipts,
    _request_id,
)

pytestmark = pytest.mark.asyncio

ORG = unique_org("rr-passages")
LEAVE = "ten unused leave days carry over into the next calendar year for every employee"
QUESTION = "how many unused leave days carry over into the next calendar year"
# Unrelated to the question: a memory stored under a document's address.
UNRELATED = "the espresso machine on the fourth floor is descaled every other friday"
_BLOCK_BOUND = "memory_ask_knowledge_block_max_chars"


def _ns(label: str) -> str:
    return f"rp-{label}-{uuid.uuid4().hex[:6]}"


def _uri(label: str) -> str:
    return f"doc://handbook/{label}-{uuid.uuid4().hex[:6]}"


def _rows(ch: Any, namespace: str, **equals: Any) -> list[dict[str, Any]]:
    return _receipts(ch, namespace, ORG, **equals)


async def _answer_rows(ch: Any, namespace: str, request_id: str) -> list[dict[str, Any]]:
    """The receipts of one answer, once they land: an answer's rows share one insert."""
    return await _landed(ch, namespace, ORG, request_id=request_id)


def _passages(rows: list[dict[str, Any]]) -> list[tuple[str, int, int]]:
    """The passage each document row names: its address, revision and chunk."""
    return [(r["item_key"], r["version"], r["chunk_idx"]) for r in rows if r["kind"] == "document"]


async def _document(agent: Any, text: str, uri: str, namespace: str = "") -> dict[str, Any]:
    """Store `text` at `uri` and return its hit once a document search serves it: the
    chunk and the revision a passage of it is read at."""
    within = {"namespace": namespace} if namespace else {}
    await _read(agent, "knowledge.add", content=text, source_uri=uri, tags=["handbook"], **within)

    async def served() -> list[dict[str, Any]]:
        out = await _read(agent, "knowledge.search", query=text, namespace_scope="this", **within)
        return [h for h in out["results"] if h["source_uri"] == uri]

    [hit] = await eventually(served, description=f"a search serves {uri}")
    assert hit["revision"] > 0
    return hit


def _passage(hit: dict[str, Any]) -> tuple[str, int, int]:
    return (hit["source_uri"], hit["revision"], hit["chunk_idx"])


async def _memory(agent: Any, key: str, value: str, **fields: Any) -> str:
    """Store a memory and return its id once a read serves it."""
    await _read(agent, "memory.set", memory_key=key, value=value, memory_type="semantic", **fields)

    whose = {"user_id": fields["user_id"]} if "user_id" in fields else {}

    async def stored() -> str:
        got = await _read(agent, "memory.get", memory_key=key, **whose)
        return str(got.get("memory_id") or "") if got["found"] else ""

    return await eventually(stored, description=f"{key} is readable")


def _served_days(ch: Any, namespace: str, memory_id: str) -> int:
    """The rows of the served-memory log for one memory."""
    return int(
        ch.query(
            "SELECT count() FROM loom.memory_served_daily"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND toString(memory_id) = {id:String}",
            parameters={"org": ORG, "ns": namespace, "id": memory_id},
        ).result_rows[0][0]
    )


async def _served_day_lands(ch: Any, agent: Any, namespace: str) -> None:
    """Serve a pinned memory in a stack and wait for its served day: the log's insert is
    queued like any earlier one of this process, so a row an earlier answer queued for
    the namespace has landed too."""
    key = f"sentinel-{uuid.uuid4().hex[:6]}"
    sentinel = await _memory(agent, key, f"the {key} is kept for the audit", pinned=True)

    async def served() -> int:
        out = await _read(agent, "memory.stack")
        assert key in [e["memory_key"] for e in out["entries"]]
        return _served_days(ch, namespace, sentinel)

    await eventually(served, description="the sentinel's served day lands")


# ---------------------------------------------------------- context.pack, memory.stack


async def test_a_pack_passage_shown_gets_one_receipt_with_its_revision(
    control_plane_url: str, ch_client: Any
) -> None:
    """The passage is printed in the knowledge section and in the stack section of one
    pack: it has one receipt, at the revision its document held, and the document's
    stored version beside it."""
    from loom import Agent

    ns, uri, rid = _ns("pack"), _uri("leave"), _request_id("pack")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _document(a, LEAVE, uri)
        out = await _read(a, "context.pack", request_id=rid, query=QUESTION, include_knowledge=True)
    assert LEAVE in out["sections"]["knowledge"] and LEAVE in out["sections"]["memory_stack"]
    assert out["rendered"].count(LEAVE) == 2

    rows = await _answer_rows(ch_client, ns, rid)
    assert _passages(rows) == [_passage(hit)]
    [row] = rows
    assert (row["operation"], row["content_sha256"]) == ("context.pack", "")
    assert row["doc_version"] > 0


async def test_a_passage_the_pack_dropped_gets_none(control_plane_url: str, ch_client: Any) -> None:
    """Two documents match and the knowledge section's budget holds one line: the
    passage printed has its row, the one left out has none."""
    from loom import Agent

    ns, rid = _ns("drop"), _request_id("drop")
    texts = {_uri(label): f"{LEAVE}; {label} " + "and so on " * 20 for label in ("north", "south")}
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hits = {uri: await _document(a, text, uri) for uri, text in texts.items()}
        out = await _read(
            a,
            "context.pack",
            request_id=rid,
            query=QUESTION,
            include_knowledge=True,
            only_sections=["knowledge"],
            section_token_budgets={"knowledge": 100},
        )
    printed = [uri for uri in texts if f"knowledge:{ns}/{uri}" in out["rendered"]]
    assert len(printed) == 1, out["rendered"]
    assert out["section_meta"]["knowledge"]["evidence_truncated"] is True

    rows = await _answer_rows(ch_client, ns, rid)
    assert _passages(rows) == [_passage(hits[printed[0]])]


async def test_a_knowledge_entry_in_a_packs_stack_section_gets_a_receipt(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri, rid = _ns("pstack"), _uri("leave"), _request_id("pstack")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _document(a, LEAVE, uri)
        out = await _read(
            a,
            "context.pack",
            request_id=rid,
            query=QUESTION,
            include_knowledge=True,
            only_sections=["memory_stack"],
        )
    assert f"[knowledge/{uri}]" in out["rendered"] and "knowledge" not in out["sections"]

    [row] = await _answer_rows(ch_client, ns, rid)
    assert _passages([row]) == [_passage(hit)]
    assert row["operation"] == "context.pack" and row["doc_version"] > 0


async def test_a_stack_knowledge_entry_gets_a_receipt(
    control_plane_url: str, ch_client: Any
) -> None:
    """The stack's own search notes nothing, so the row's revision and stored version
    come from the stack's render."""
    from loom import Agent

    ns, uri, rid = _ns("stack"), _uri("leave"), _request_id("stack")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _document(a, LEAVE, uri)
        out = await _read(
            a, "memory.stack", request_id=rid, include_knowledge=True, seed_query=QUESTION
        )
    assert [(e["section"], e["memory_key"]) for e in out["entries"]] == [("knowledge", uri)]

    [row] = await _answer_rows(ch_client, ns, rid)
    assert _passages([row]) == [_passage(hit)]
    assert row["operation"] == "memory.stack" and row["doc_version"] > 0


async def test_a_pack_passage_writes_no_served_day(control_plane_url: str, ch_client: Any) -> None:
    """A memory is stored under the document's address. The pack prints the passage and
    not the memory, so the served-memory log holds no day for it."""
    from loom import Agent

    ns, uri, rid = _ns("pday"), _uri("leave"), _request_id("pday")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _document(a, LEAVE, uri)
        namesake = await _memory(a, uri, UNRELATED)
        out = await _read(
            a,
            "context.pack",
            request_id=rid,
            query=QUESTION,
            include_knowledge=True,
            only_sections=["knowledge"],
        )
        assert LEAVE in out["rendered"] and UNRELATED not in out["rendered"]
        assert _passages(await _answer_rows(ch_client, ns, rid)) == [_passage(hit)]
        await _served_day_lands(ch_client, a, ns)
    assert _served_days(ch_client, ns, namesake) == 0


async def test_a_stack_knowledge_entry_writes_no_served_day(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri, rid = _ns("sday"), _uri("leave"), _request_id("sday")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _document(a, LEAVE, uri)
        namesake = await _memory(a, uri, UNRELATED)
        out = await _read(
            a, "memory.stack", request_id=rid, include_knowledge=True, seed_query=QUESTION
        )
        assert ("knowledge", uri) in [(e["section"], e["memory_key"]) for e in out["entries"]]
        assert _passages(await _answer_rows(ch_client, ns, rid)) == [_passage(hit)]
        await _served_day_lands(ch_client, a, ns)
    assert _served_days(ch_client, ns, namesake) == 0


async def test_a_passage_of_another_namespace_is_filed_under_that_namespace(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """A pack of one namespace prints a passage of another the caller may read: the row
    is filed where the document is, beside the home namespace's memory row under one
    request."""
    from loom import Agent

    home, other, uri, rid = _ns("home"), _ns("other"), _uri("leave"), _request_id("cross")
    token = mint_test_token(org=ORG, namespaces=[home, other], roles=["writer"])
    async with Agent(
        org=ORG, namespace=home, agent="w", base_url=control_plane_url, api_key=token
    ) as a:
        hit = await _document(a, LEAVE, uri, namespace=other)
        await _memory(a, "leave_policy", LEAVE)
        out = await _read(
            a,
            "context.pack",
            request_id=rid,
            query=QUESTION,
            include_knowledge=True,
            only_sections=["memories", "knowledge"],
        )
    assert f"knowledge:{other}/{uri}" in out["rendered"]

    there = await _answer_rows(ch_client, other, rid)
    assert _passages(there) == [_passage(hit)] and len(there) == 1
    here = _rows(ch_client, home, request_id=rid)
    assert [(r["kind"], r["item_key"]) for r in here] == [("memory", "leave_policy")]
    # one answer, one reader: both rows carry the same request, operation and reader
    reader = ("operation", "request_id", "run_id", "actor", "token_id", "agent", "consumer")
    assert [there[0][c] for c in reader] == [here[0][c] for c in reader]


async def test_the_run_lists_the_document_a_pack_served(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri = _ns("run"), _uri("leave")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _document(a, LEAVE, uri)
        run = str((await a.run.begin(goal="answer a leave question"))["run_id"])
        await _read(a, "context.pack", run, query=QUESTION, include_knowledge=True)
        await _landed(ch_client, ns, ORG, run_id=run)
        answer = await a.run.reliance(run)
    assert answer["found"] is True
    [item] = answer["items"]
    assert (item["kind"], item["key"], item["state"]) == ("document", uri, "returned")
    # A pack reads today's state: its passage is listed as a current read.
    assert [(r["versions"], r["past_time"]) for r in item["revisions"]] == [
        ([str(hit["revision"])], False)
    ]


async def test_a_private_mirrors_passage_is_receipted_in_the_private_store(
    control_plane_url: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace with an active mirrored source: a pack and a stack that read documents
    there serve the mirrored passage to the reader its access list admits, and their
    receipts go to `loom.read_receipts_private` with no content hash, none to
    `loom.read_receipts`. The handlers run here as the transport runs them for a person's
    session, on a server that requires auth, which is where a mirrored copy is served.
    The same reader's pack of a namespace with no mirrored source is the control: its
    passage receipt lands in the ordinary store through the same sender."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import instances, pg, request_work
    from server.core.ch import get_client
    from server.core.logging_config import request_id_var
    from server.knowledge.domain.access_list import AccessList
    from server.memory.api.models_context import ContextPackInput
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import after_write
    from server.memory.store import read_receipts as store
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.settings import settings
    from tests.integration import _mirrored_copy

    mirrored, plain = _ns("mirror"), _ns("plain")
    secret = f"the vault code {uuid.uuid4().hex} opens the east archive"
    public = f"the reading room {uuid.uuid4().hex} opens at nine"
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    # This process sends no heartbeat: the replica check reads the table's migration.
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": store.MIGRATION_V2}])
    monkeypatch.setattr(settings, "read_receipts_enabled", True)

    async def served(op: str, input: Any, request_id: str) -> Any:
        """One request in a task of its own, as the transport runs it: what a call binds
        (its principal, the fan-out resolved for it, its request bag) ends with the call."""

        async def call() -> Any:
            set_current_auth(reader(input.namespace))
            request_id_var.set(request_id)
            with request_work.bind(request_work.RequestWork()):
                return await OPERATIONS_BY_NAME[op].handler(input)

        return await asyncio.create_task(call())

    def reader(namespace: str) -> AuthInfo:
        return AuthInfo(
            subject="source-owner",
            org=ORG,
            namespaces=(namespace,),
            roles=(Role.VIEWER,),
            is_service_account=False,
            session_id=str(uuid.uuid4()),
        )

    requests = {name: _request_id(name) for name in ("pack", "stack", "control")}
    client = get_client()
    await client.connect()
    try:
        await _mirrored_copy.install(
            ORG, mirrored, secret, AccessList(owner="source-owner"), embed=secret
        )
        await _mirrored_copy.document(ORG, plain, "doc://plain", public, title="Reading room")
        at = {"org": ORG, "namespace": mirrored, "agent": "w"}
        pack = await served(
            "context.pack",
            ContextPackInput(**at, query=secret, include_knowledge=True),
            requests["pack"],
        )
        stack = await served(
            "memory.stack",
            MemoryStackInput(**at, include_knowledge=True, seed_query=secret),
            requests["stack"],
        )
        control = await served(
            "context.pack",
            ContextPackInput(
                org=ORG, namespace=plain, agent="w", query=public, include_knowledge=True
            ),
            requests["control"],
        )
        await after_write.drain()
    finally:
        try:
            await client.disconnect()
        finally:
            await pg.close_pool()

    # the mirrored passage was shown, in the pack and in the stack
    assert secret in pack.rendered and secret in [e.value for e in stack.entries]
    assert public in control.rendered
    landed = await _answer_rows(ch_client, plain, requests["control"])
    assert [r["item_key"] for r in landed] == ["doc://plain"]
    marked = {"org": ORG, "ids": [requests["pack"], requests["stack"]]}

    def stored(table: str) -> list[tuple[Any, ...]]:
        return sorted(
            ch_client.query(
                f"SELECT request_id, kind, namespace, content_sha256 FROM {table}"
                " WHERE org = {org:String} AND request_id IN {ids:Array(String)}",
                parameters=marked,
            ).result_rows
        )

    # One row for each answer, the mirrored passage under the namespace it was read in,
    # with no content hash.
    assert stored("loom.read_receipts_private") == sorted(
        (rid, "document", mirrored, "") for rid in marked["ids"]
    )
    assert stored("loom.read_receipts") == []


@pytest_asyncio.fixture
async def admin(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Any]:
    """The org's admin, who runs erasures; no timeout, as the erasure ops declare theirs."""
    from loom import Agent

    token = mint_test_token(org=ORG, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    async with Agent(
        org=ORG,
        namespace=_ns("adm"),
        agent="platform-admin",
        base_url=control_plane_url,
        api_key=token,
    ) as a:
        yield a


def _deleted(result: dict[str, Any]) -> int:
    assert result["status"] == "completed", result
    steps = {s["step"]: s for s in result["steps"]}
    return int(steps["read_receipts.delete"]["rows_affected"])


@pytest.mark.slow
async def test_a_readers_erasure_deletes_that_readers_passage_receipts(
    control_plane_url: str, ch_client: Any, admin: Any
) -> None:
    from loom import Agent

    ns, uri = _ns("user"), _uri("leave")
    erased, kept = f"alice-{uuid.uuid4().hex[:6]}", f"bob-{uuid.uuid4().hex[:6]}"
    asked = {user: _request_id(user[:5]) for user in (erased, kept)}
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _document(a, LEAVE, uri)
        for user, rid in asked.items():
            await _read(
                a,
                "context.pack",
                request_id=rid,
                query=QUESTION,
                include_knowledge=True,
                user_id=user,
            )
    for user, rid in asked.items():
        rows = await _answer_rows(ch_client, ns, rid)
        assert _passages(rows) == [_passage(hit)] and {r["user_id"] for r in rows} == {user}

    assert _deleted(await admin.erasure.request_user_id(erased, requester="ops@example.com")) >= 1
    assert _rows(ch_client, ns, user_id=erased) == []
    assert _passages(_rows(ch_client, ns, request_id=asked[kept])) == [_passage(hit)]


@pytest.mark.slow
async def test_a_namespace_erasure_deletes_passage_receipts_filed_under_it_by_another_namespaces_pack(
    control_plane_url: str, ch_client: Any, admin: Any, mint_test_token: Any
) -> None:
    """The pack was asked in `home` and printed a passage of `other`: erasing `other`
    removes the passage's row, and the pack's memory row in `home` stays."""
    from loom import Agent

    home, other, uri, rid = _ns("ehome"), _ns("eother"), _uri("leave"), _request_id("erase")
    token = mint_test_token(org=ORG, namespaces=[home, other], roles=["writer"])
    async with Agent(
        org=ORG, namespace=home, agent="w", base_url=control_plane_url, api_key=token
    ) as a:
        hit = await _document(a, LEAVE, uri, namespace=other)
        await _memory(a, "leave_policy", LEAVE)
        await _read(
            a,
            "context.pack",
            request_id=rid,
            query=QUESTION,
            include_knowledge=True,
            only_sections=["memories", "knowledge"],
        )
    assert _passages(await _answer_rows(ch_client, other, rid)) == [_passage(hit)]

    assert _deleted(await admin.erasure.request_namespace(other, requester="ops@example.com")) >= 1
    assert _rows(ch_client, other) == []
    assert [r["item_key"] for r in _rows(ch_client, home, request_id=rid)] == ["leave_policy"]


# The calls a stress test keeps in flight. All 200 in flight fill the process's ClickHouse
# connections: the server then answers without its document leg and loses the receipts
# of an insert that found no connection, as it is built to, and neither is under test.
_IN_FLIGHT = 16


async def _post_all(base_url: str, op: str, prefix: str, bodies: list[dict[str, Any]]) -> list[Any]:
    """Every body as one `op` call, each under its own request id `<prefix><i>`, issued
    together with `_IN_FLIGHT` in flight. A refusal of the namespace's rate limit (429)
    or of a process whose ClickHouse connections are all busy (503 `OVERLOADED`) is
    waited out for the time it names and the call sent again, forty rounds at most: a
    refused call was not answered, so it wrote nothing."""
    gate = asyncio.Semaphore(_IN_FLIGHT)

    async def one(client: httpx.AsyncClient, i: int) -> Any:
        async def send() -> httpx.Response:
            headers = {"X-Request-Id": f"{prefix}{i}"}
            return await client.post(f"/v1/{op}", json=bodies[i], headers=headers)

        async with gate:
            for _ in range(40):
                r = await past_rate_limit(send)
                detail = r.json().get("detail") if r.status_code == 503 else None
                if not isinstance(detail, dict) or detail.get("code") != "OVERLOADED":
                    break
                await asyncio.sleep(float(detail.get("retry_after_s") or 1))
        assert r.status_code == 200, r.text[:300]
        return r.json()

    async with httpx.AsyncClient(base_url=base_url, timeout=300.0) as client:
        return list(await asyncio.gather(*(one(client, i) for i in range(len(bodies)))))


def _by_request(ch: Any, namespaces: list[str], prefix: str) -> dict[str, list[tuple[str, str]]]:
    """Per request id that starts with `prefix`: the (kind, item) of each of its rows."""
    rows = ch.query(
        "SELECT request_id, kind, item_key FROM loom.read_receipts"
        " WHERE org = {org:String} AND namespace IN {ns:Array(String)}"
        " AND startsWith(request_id, {prefix:String}) ORDER BY request_id, kind, item_key",
        parameters={"org": ORG, "ns": namespaces, "prefix": prefix},
    ).result_rows
    held: dict[str, list[tuple[str, str]]] = {}
    for request_id, kind, key in rows:
        held.setdefault(str(request_id), []).append((str(kind), str(key)))
    return held


async def test_two_hundred_concurrent_packs_write_one_receipt_for_each_passage_shown(
    control_plane_url: str, ch_client: Any
) -> None:
    """200 packs issued together, each under its own request id, share the sender's
    inserts: every request has exactly the passage its own answer printed, once, and
    the memory stored under the document's address has no served day."""
    from loom import Agent

    ns, uri, packs = _ns("many"), _uri("leave"), 200
    prefix = f"rp-many-{uuid.uuid4().hex[:8]}-"
    body = {
        "org": ORG,
        "namespace": ns,
        "agent": "w",
        "query": QUESTION,
        "include_knowledge": True,
        "only_sections": ["knowledge"],
    }
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await _document(a, LEAVE, uri)
        namesake = await _memory(a, uri, UNRELATED)
        answers = await _post_all(control_plane_url, "context.pack", prefix, [body] * packs)
        # a pack whose document leg was dropped prints no passage and is owed no row
        expected = {
            f"{prefix}{i}": [("document", uri)]
            for i, answer in enumerate(answers)
            if LEAVE in answer["rendered"]
        }
        assert len(expected) > packs // 2

        async def every_pack() -> dict[str, list[tuple[str, str]]]:
            held = _by_request(ch_client, [ns], prefix)
            return held if len(held) >= len(expected) else {}

        await eventually(every_pack, max_wait=60.0, description="every pack is receipted")
        await _served_day_lands(ch_client, a, ns)
    # after a later answer's rows landed: no request holds a second or a stray row
    assert _by_request(ch_client, [ns], prefix) == expected
    assert _served_days(ch_client, ns, namesake) == 0


# ------------------------------------------------------------ memory.ask, memory.brief


async def _answerable(agent: Any, uri: str) -> dict[str, Any]:
    """A namespace the question is answered in: a memory that matches it, so the ask
    synthesizes, and a document that matches it. Returns the document's hit."""
    hit = await _document(agent, LEAVE, uri)
    await _memory(agent, "leave_policy", LEAVE)
    return hit


async def test_an_ask_passage_in_the_block_gets_a_receipt(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri, rid = _ns("ask"), _uri("leave"), _request_id("ask")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _answerable(a, uri)
        out = await _read(a, "memory.ask", request_id=rid, query=QUESTION)
    assert (out["source"], out["knowledge_hits"]) == ("synthesized", 1)

    rows = await _answer_rows(ch_client, ns, rid)
    assert _passages(rows) == [_passage(hit)]
    assert {(r["kind"], r["item_key"]) for r in rows} == {
        ("memory", "leave_policy"),
        ("document", uri),
    }
    [passage] = [r for r in rows if r["kind"] == "document"]
    assert passage["operation"] == "memory.ask" and passage["doc_version"] > 0


@pytest_asyncio.fixture
async def block_bound(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """An admin client for the live setting; the override is cleared afterwards."""
    import os

    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10.0, headers=headers) as c:
        try:
            yield c
        finally:
            cleared = await c.post(
                "/v1/admin/settings.set", json={"name": _BLOCK_BOUND, "clear": True}
            )
            if "no override to reset" not in cleared.text:  # the test left one set
                assert cleared.status_code == 200, cleared.text
                await overrides_adopted()


async def test_a_hit_the_block_dropped_gets_none(
    control_plane_url: str, ch_client: Any, block_bound: httpx.AsyncClient
) -> None:
    """Two documents match. At the default bound the block holds both passages and both
    are receipted; with the bound lowered to one line the block drops the lower ranked,
    which then has no row, while the search still found both (`knowledge_hits`)."""
    from loom import Agent

    ns, whole, cut = _ns("bound"), _request_id("whole"), _request_id("cut")
    texts = {_uri(label): f"{LEAVE}; {label} " + "and so on " * 10 for label in ("north", "south")}
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hits = {uri: await _document(a, text, uri) for uri, text in texts.items()}
        await _memory(a, "leave_policy", LEAVE)
        ask = {"query": QUESTION, "precedents": False, "llm_cache": False}
        both = await _read(a, "memory.ask", request_id=whole, **ask)
        # one line of the block is its label and about 190 characters of passage
        lowered = {"name": _BLOCK_BOUND, "value": 400}
        assert (await block_bound.post("/v1/admin/settings.set", json=lowered)).status_code == 200
        await overrides_adopted()
        one = await _read(a, "memory.ask", request_id=cut, **ask)
    assert (both["source"], both["knowledge_hits"]) == ("synthesized", 2)
    assert (one["source"], one["knowledge_hits"]) == ("synthesized", 2)

    kept_whole = _passages(await _answer_rows(ch_client, ns, whole))
    assert sorted(kept_whole) == sorted(_passage(hit) for hit in hits.values())
    # the cut block holds one line: one of the two passages has a row, the other none
    [kept_cut] = _passages(await _answer_rows(ch_client, ns, cut))
    assert kept_cut in kept_whole


async def test_an_ask_that_ended_before_synthesis_receipts_no_passage(
    control_plane_url: str, ch_client: Any
) -> None:
    """No model was given a passage: with synthesis off the request has its memory row
    and no document row, and an ask that abstains for want of a matching memory has no
    document row either, though each namespace holds a document that matches."""
    from loom import Agent

    held, bare = _ns("nosynth"), _ns("abstain")
    retrieval, abstained, later = (_request_id(x) for x in ("retr", "abst", "later"))
    async with Agent(org=ORG, namespace=held, agent="w", base_url=control_plane_url) as a:
        await _answerable(a, _uri("leave"))
        out = await _read(
            a, "memory.ask", request_id=retrieval, query=QUESTION, allow_synthesis=False
        )
    assert (out["source"], out["knowledge_hits"]) == ("retrieval_only", 0)
    rows = await _answer_rows(ch_client, held, retrieval)
    assert [(r["kind"], r["item_key"]) for r in rows] == [("memory", "leave_policy")]

    async with Agent(org=ORG, namespace=bare, agent="w", base_url=control_plane_url) as a:
        uri = _uri("leave")
        await _document(a, LEAVE, uri)
        out = await _read(a, "memory.ask", request_id=abstained, query=QUESTION)
        assert (out["abstain"], out["knowledge_hits"]) == (True, 0)
        # a later read's receipt has landed, so the ask's would have by now
        await _read(a, "knowledge.get", request_id=later, source_uri=uri)
    await _answer_rows(ch_client, bare, later)
    assert _passages(_rows(ch_client, bare, request_id=abstained)) == []


async def test_a_brief_receipts_the_passages_of_its_ask_once(
    control_plane_url: str, ch_client: Any
) -> None:
    """The brief runs the ask inside its own request: the passage has one row, under the
    brief's operation, and none under the ask's."""
    from loom import Agent

    ns, uri, rid = _ns("brief"), _uri("leave"), _request_id("brief")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _answerable(a, uri)
        out = await _read(a, "memory.brief", request_id=rid, query=QUESTION)
    assert out["answer"] and out["abstained"] is False

    rows = await _answer_rows(ch_client, ns, rid)
    assert _passages(rows) == [_passage(hit)]
    assert {r["operation"] for r in rows} == {"memory.brief"}
    assert Counter(r["kind"] for r in rows) == {"memory": 1, "document": 1}


async def test_the_run_lists_the_document_an_ask_was_given(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, uri = _ns("askrun"), _uri("leave")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _answerable(a, uri)
        run = str((await a.run.begin(goal="answer a leave question"))["run_id"])
        out = await _read(a, "memory.ask", run, query=QUESTION)
        assert out["source"] == "synthesized"
        await _landed(ch_client, ns, ORG, run_id=run)
        answer = await a.run.reliance(run)
    listed = {
        (i["kind"], i["key"]): [(r["versions"], r["past_time"]) for r in i["revisions"]]
        for i in answer["items"]
    }
    assert listed[("document", uri)] == [([str(hit["revision"])], False)]
    assert set(listed) == {("document", uri), ("memory", "leave_policy")}


@pytest.mark.slow
async def test_a_readers_erasure_deletes_the_passage_receipts_of_an_ask(
    control_plane_url: str, ch_client: Any, admin: Any
) -> None:
    from loom import Agent

    ns, uri = _ns("askuser"), _uri("leave")
    erased, kept = f"carol-{uuid.uuid4().hex[:6]}", f"dave-{uuid.uuid4().hex[:6]}"
    asked = {user: _request_id(user[:5]) for user in (erased, kept)}
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        hit = await _document(a, LEAVE, uri)
        for user, rid in asked.items():
            # the memory the ask synthesizes from is the user's own
            await _memory(a, f"leave_policy_{user}", LEAVE, user_id=user)
            out = await _read(a, "memory.ask", request_id=rid, query=QUESTION, user_id=user)
            assert out["source"] == "synthesized"
    for user, rid in asked.items():
        rows = await _answer_rows(ch_client, ns, rid)
        assert _passages(rows) == [_passage(hit)] and {r["user_id"] for r in rows} == {user}

    assert _deleted(await admin.erasure.request_user_id(erased, requester="ops@example.com")) >= 2
    assert _rows(ch_client, ns, user_id=erased) == []
    assert _passages(_rows(ch_client, ns, request_id=asked[kept])) == [_passage(hit)]


async def test_two_hundred_concurrent_asks_write_one_receipt_for_each_passage_given(
    control_plane_url: str, ch_client: Any
) -> None:
    """200 asks issued together over two namespaces, each under its own request id:
    every request has the rows its own answer carried, once: its memory row, and the
    passage of its own namespace's document where the model was given it. No request
    holds a row of the other namespace's document."""
    from loom import Agent

    spaces, asks = [_ns("east"), _ns("west")], 200
    prefix = f"rp-asks-{uuid.uuid4().hex[:8]}-"
    uris = {ns: _uri(ns[3:7]) for ns in spaces}
    for ns in spaces:
        async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
            await _answerable(a, uris[ns])
    bodies = [
        {
            "org": ORG,
            "namespace": spaces[i % 2],
            "agent": "w",
            "query": QUESTION,
            "precedents": False,
            "llm_cache": False,
        }
        for i in range(asks)
    ]
    answers = await _post_all(control_plane_url, "memory.ask", prefix, bodies)

    def carried(i: int, answer: dict[str, Any]) -> list[tuple[str, str]]:
        # `knowledge_hits` is 0 for an answer whose document leg was dropped
        passage = [("document", uris[spaces[i % 2]])] if answer["knowledge_hits"] else []
        return passage + [("memory", str(h["memory_key"])) for h in answer["results"]]

    expected = {f"{prefix}{i}": carried(i, answer) for i, answer in enumerate(answers)}
    assert all(rows.count(("memory", "leave_policy")) == 1 for rows in expected.values())
    assert sum(
        ("document", uris[spaces[i % 2]]) in expected[f"{prefix}{i}"] for i in range(asks)
    ) > (asks // 2)

    async def every_ask() -> dict[str, list[tuple[str, str]]]:
        held = _by_request(ch_client, spaces, prefix)
        return held if len(held) >= asks else {}

    await eventually(every_ask, max_wait=60.0, description="every ask is receipted")
    # a later read's receipt has landed, so no request holds a second or a stray row
    later = f"{prefix}later"
    async with Agent(org=ORG, namespace=spaces[0], agent="w", base_url=control_plane_url) as a:
        await _read(a, "knowledge.get", request_id=later, source_uri=uris[spaces[0]])
    await _answer_rows(ch_client, spaces[0], later)
    held = _by_request(ch_client, spaces, prefix)
    assert held.pop(later) == [("document", uris[spaces[0]])]
    assert held == expected
