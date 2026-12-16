"""An MCP session's implicit run, through the transport, on the auth-on server.

A token minted with `read_scope=own_session` acts as the user and session its
calls name. The run the transport begins for its MCP session is filed under
that user and that session (not the MCP session id), every write carries the
run's stored id, and the client's DELETE /mcp completes it.

Two tokens sending the same (client-chosen) session id hold two runs: each
one's writes carry its own, and each one's DELETE completes only its own.

A DELETE right after a call, on another connection, completes the run without
freezing a count the ledger had not caught up with: every call is there by id.

A token pinned to a user reads a document naming another user, on an op whose input
takes no user: the read is served as the pin, begins the session's run under the pin,
and its receipt and op ledger row name that run.

Those need a server that enforces auth (the isolation step of CI) and skip otherwise.

A read whose input has no `run_id` is filed under the session's run like any other
read, and a run opened in the session with `run.begin` records that run, so the
session's reads made while it was open join it and those made before or after do not.
A run opened over HTTP names no session run and is read by its own id. These three run
with auth on or off.

All skip without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.unit.test_run_reads_statement_sql import statement_for_a_run_opened_over_mcp

USER, APP_SESSION = "user-s", "app-session-1"
FACT = "the nightly backup of the orders cluster runs at 02:00 UTC"
KEY, URI, PATH = "backup_window", "doc://runbooks/backup", "src/backup.py"
NOTE = "backup_window_checked"
# A receipt's `ts` is a whole second: a read this far from a run's start or close is
# in another second than it.
PAST_THE_SECOND = 1.1


def _subject() -> str:
    return f"sa:mcp-scope-{uuid.uuid4().hex[:6]}"


def _mint(org: str, ns: str, subject: str = "", **claims: Any) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject or _subject(),
        org=org,
        namespaces=[ns],
        roles=["writer"],
        ttl_seconds=900,
        is_service_account=True,
        **claims,
    )


def _headers(token: str, session: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": session,
        "Accept": "application/json, text/event-stream",
    }


async def _memory_set(c: httpx.AsyncClient, token: str, session: str, ns: str, key: str) -> None:
    arguments = {"namespace": ns, "session_id": APP_SESSION, "memory_key": key, "value": key}
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_memory_set", "arguments": arguments},
    }
    r = await c.post("/mcp", json=body, headers=_headers(token, session))
    assert r.status_code == 200 and "error" not in r.json(), r.text[:400]


async def _require_auth(c: httpx.AsyncClient) -> None:
    r = await c.post("/v1/memory.get", json={"org": "o", "namespace": "n", "memory_key": "k"})
    if r.status_code == 200:
        pytest.skip("the server does not enforce auth")


async def _published_memories(ch_client: Any, org: str, expected: int) -> None:
    async def published() -> bool:
        return (
            ch_client.query(
                "SELECT count() FROM loom.memory FINAL WHERE org = {org:String}",
                parameters={"org": org},
            ).result_rows[0][0]
            == expected
        )

    await eventually(published, description="the MCP memories to be published")


@pytest.mark.asyncio
async def test_a_session_scoped_tokens_run_is_filed_under_its_session(
    control_plane_url: str, ch_client: Any
) -> None:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        await _require_auth(c)
        org, ns = unique_org("mcp-scope"), "ns"
        token = _mint(org, ns, read_scope="own_session", read_user_id=USER)
        session = uuid.uuid4().hex
        for i in range(3):
            await _memory_set(c, token, session, ns, f"rv/fact/{i}")
        r = await c.delete("/mcp", headers=_headers(token, session))
        assert r.status_code == 200 and r.json()["run_closed"] is True, r.text[:400]

    runs = ch_client.query(
        "SELECT run_id, user_id, session_id, status FROM loom.agent_runs FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": ns},
    ).result_rows
    assert len(runs) == 1
    run_id, user, row_session, status = runs[0]
    assert (user, row_session, status) == (USER, APP_SESSION, "completed")
    await _published_memories(ch_client, org, 3)
    stamped = ch_client.query(
        "SELECT DISTINCT run_id FROM loom.memory FINAL WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    assert stamped == [(run_id,)]


@pytest.mark.asyncio
async def test_two_tokens_sending_one_session_id_hold_two_runs(
    control_plane_url: str, ch_client: Any
) -> None:
    org, session = unique_org("mcp-two"), uuid.uuid4().hex
    tokens = {ns: _mint(org, ns) for ns in ("ns-a", "ns-b")}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        await _require_auth(c)
        for ns, token in tokens.items():
            for i in range(2):
                await _memory_set(c, token, session, ns, f"rv/fact/{ns}/{i}")
        r = await c.delete("/mcp", headers=_headers(tokens["ns-b"], session))
        assert r.json()["run_closed"] is True, r.text[:400]

    runs = dict(
        ch_client.query(
            "SELECT namespace, status FROM loom.agent_runs FINAL WHERE org = {org:String}",
            parameters={"org": org},
        ).result_rows
    )
    assert runs == {"ns-a": "active", "ns-b": "completed"}
    await _published_memories(ch_client, org, 4)
    stamped = ch_client.query(
        "SELECT namespace, uniqExact(run_id) FROM loom.memory FINAL WHERE org = {org:String} "
        "GROUP BY namespace ORDER BY namespace",
        parameters={"org": org},
    ).result_rows
    assert stamped == [("ns-a", 1), ("ns-b", 1)]


@pytest.mark.asyncio
async def test_a_delete_right_after_a_call_keeps_every_call_in_the_ledger(
    control_plane_url: str, ch_client: Any
) -> None:
    org, ns, session = unique_org("mcp-fast"), "ns", uuid.uuid4().hex
    token = _mint(org, ns)
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        await _require_auth(c)
        for i in range(3):
            await _memory_set(c, token, session, ns, f"rv/fact/{i}")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        r = await c.delete("/mcp", headers=_headers(token, session))
        assert r.status_code == 200 and r.json()["run_closed"] is True, r.text[:400]

    ((run_id, status, metadata),) = ch_client.query(
        "SELECT run_id, status, metadata FROM loom.agent_runs FINAL WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    assert status == "completed" and "calls" not in json.loads(metadata)

    async def _all_ledgered() -> bool:
        return (
            ch_client.query(
                "SELECT count() FROM loom.agent_events WHERE run_id = {rid:String} "
                "AND operation = 'memory.set'",
                parameters={"rid": run_id},
            ).result_rows[0][0]
            == 3
        )

    await eventually(_all_ledgered, description="the session's three calls in the ledger")


@pytest.mark.asyncio
async def test_a_runs_goal_never_shows_what_a_call_sent(
    control_plane_url: str, ch_client: Any
) -> None:
    """The run row sits in the caller's default namespace, which other principals
    read; whatever the session's first call is, the goal is a label."""
    from server.auth.jwt import mint_token

    org = unique_org("mcp-goal")
    token = mint_token(
        subject=f"sa:mcp-goal-{uuid.uuid4().hex[:6]}",
        org=org,
        namespaces=["ns-a", "ns-b"],
        roles=["writer"],
        ttl_seconds=900,
        is_service_account=True,
    )
    search = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "loom_search",
            "arguments": {"query": "SECRET question", "namespace_scope": "this"},
        },
    }
    sessions = [uuid.uuid4().hex for _ in range(3)]
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        await _require_auth(c)
        await _memory_set(c, token, sessions[0], "ns-b", "SECRET-ns-b-only")
        await _memory_set(c, token, sessions[1], "ns-a", "SECRET-ns-a-key")
        r = await c.post("/mcp", json=search, headers=_headers(token, sessions[2]))
        assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
        for session in sessions:
            r = await c.delete("/mcp", headers=_headers(token, session))
            assert r.json()["run_closed"] is True, r.text[:400]

    rows = ch_client.query(
        "SELECT namespace, agent, goal FROM loom.agent_runs FINAL WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    assert len(rows) == 3 and {namespace for namespace, _, _ in rows} == {"ns-a"}
    assert all(goal == f"mcp session ({agent})" for _, agent, goal in rows), rows


async def _http(c: httpx.AsyncClient, token: str, op: str, **body: Any) -> dict[str, Any]:
    r = await c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text[:400]
    return r.json()


async def _op_result(
    c: httpx.AsyncClient, token: str, session: str, op: str, **arguments: Any
) -> dict[str, Any]:
    """One op by name in the MCP session (`loom_op`): the tool's result, a refusal included."""
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": op, "arguments": arguments}},
    }
    r = await c.post("/mcp", json=body, headers=_headers(token, session))
    assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
    return r.json()["result"]


async def _op(
    c: httpx.AsyncClient, token: str, session: str, op: str, **arguments: Any
) -> dict[str, Any]:
    """One op by name in the MCP session (`loom_op`): its structured answer."""
    result = await _op_result(c, token, session, op, **arguments)
    assert result["isError"] is False, result
    return result["structuredContent"]


async def _stored_fact(c: httpx.AsyncClient, token: str, org: str, ns: str) -> str:
    """A memory row anchored to a file and a document, written over HTTP outside any
    session, once the reads a session makes serve them. Returns the row's id."""
    identity = {"org": org, "namespace": ns, "agent": "w"}
    written = await _http(
        c, token, "memory.set", **identity, memory_key=KEY, value=FACT, files=[PATH]
    )
    memory_id = str(written["memory_id"])
    await _http(c, token, "knowledge.add", **identity, source_uri=URI, content=FACT)

    async def readable() -> bool:
        document = await _http(c, token, "knowledge.get", org=org, namespace=ns, source_uri=URI)
        row = await _http(c, token, "memory.get_by_id", org=org, memory_id=memory_id)
        block = await _http(c, token, "memory.for_file", org=org, namespace=ns, path=PATH)
        return bool(document["found"] and row["found"] and block["hits"])

    await eventually(readable, description="the fact and the document read back")
    return memory_id


@pytest.mark.asyncio
async def test_reads_with_no_run_id_field_are_filed_under_the_sessions_run(
    control_plane_url: str, ch_client: Any
) -> None:
    """The input of these reads has no `run_id`, so the session's run is the only label
    their receipts and ledger rows can carry. A receipt names the token as its reader
    and the connection as its session, and a session that only reads has a run row,
    which names no session run: it is the session's run itself."""
    from server.tasks.domain.session_runs import session_run_id

    org, ns, session, subject = unique_org("mcp-label"), "ns", uuid.uuid4().hex, _subject()
    token = _mint(org, ns, subject)
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        memory_id = await _stored_fact(c, token, org, ns)
        document = await _op(c, token, session, "knowledge.get", namespace=ns, source_uri=URI)
        row = await _op(c, token, session, "memory.get_by_id", memory_id=memory_id)
        block = await _op(c, token, session, "memory.for_file", namespace=ns, path=PATH)
        await _op(c, token, session, "procedure.match", namespace=ns, situation="a deploy fails")
    assert document["found"] and row["memory_key"] == KEY
    assert [hit["memory_key"] for hit in block["hits"]] == [KEY]

    label = session_run_id(org, subject, session)
    reads = {"knowledge.get", "memory.get_by_id", "memory.for_file"}

    async def receipts() -> set[tuple[Any, ...]]:
        rows = ch_client.query(
            "SELECT operation, kind, item_key, run_id, actor FROM loom.read_receipts"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND session_id = {session:String}",
            parameters={"org": org, "ns": ns, "session": session},
        ).result_rows
        return set(rows) if reads <= {r[0] for r in rows} else set()

    assert await eventually(receipts, description="the session's receipts land") == {
        ("knowledge.get", "document", URI, label, subject),
        ("memory.get_by_id", "memory", KEY, label, subject),
        ("memory.for_file", "memory", KEY, label, subject),
    }

    async def ledgered() -> set[tuple[Any, ...]]:
        rows = ch_client.query(
            "SELECT operation, run_id FROM loom.agent_events"
            " WHERE org = {org:String} AND transport = 'mcp'",
            parameters={"org": org},
        ).result_rows
        return set(rows) if len(rows) == 4 else set()

    assert await eventually(ledgered, description="the session's four calls in the ledger") == {
        (op, label) for op in (*reads, "procedure.match")
    }

    async def session_run() -> list[tuple[Any, ...]]:
        return list(
            ch_client.query(
                "SELECT run_id, environment, session_id, metadata FROM loom.agent_runs FINAL"
                " WHERE org = {org:String} AND namespace = {ns:String}",
                parameters={"org": org, "ns": ns},
            ).result_rows
        )

    ((run_id, environment, row_session, metadata),) = await eventually(
        session_run, description="the session's run row lands"
    )
    assert (run_id, environment, row_session) == (label, "mcp", session)
    assert json.loads(metadata) == {"implicit": True, "transport": "mcp", "subject": subject}


@pytest.mark.asyncio
async def test_a_pinned_tokens_document_read_naming_another_user_is_filed_under_its_run(
    control_plane_url: str, ch_client: Any
) -> None:
    """`knowledge.get` takes no `user_id`, so the read scope gate serves a token pinned
    to a user as that user, whatever user the call names. The session's run takes its
    caller from the same input: the read begins the run, filed under the pin, and its
    receipt and its op ledger row name it. A caller read from the call's arguments has
    no run here, since the pin refuses the other user: the three would name none."""
    from server.tasks.domain.session_runs import session_run_id

    org, ns, session, subject = unique_org("mcp-pin"), "ns", uuid.uuid4().hex, _subject()
    writer = _mint(org, ns)
    reader = _mint(org, ns, subject, read_scope="own_user", read_user_id=USER)
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        await _require_auth(c)
        identity = {"org": org, "namespace": ns, "agent": "w"}
        await _http(c, writer, "knowledge.add", **identity, source_uri=URI, content=FACT)

        async def readable() -> bool:
            stored = await _http(c, writer, "knowledge.get", org=org, namespace=ns, source_uri=URI)
            return bool(stored["found"])

        await eventually(readable, description="the document reads back")
        document = await _op(
            c, reader, session, "knowledge.get", namespace=ns, source_uri=URI, user_id="user-other"
        )
    assert document["found"]
    label = session_run_id(org, subject, session)

    async def receipts() -> list[tuple[Any, ...]]:
        return list(
            ch_client.query(
                "SELECT operation, item_key, user_id, run_id FROM loom.read_receipts"
                " WHERE org = {org:String} AND actor = {actor:String}",
                parameters={"org": org, "actor": subject},
            ).result_rows
        )

    assert await eventually(receipts, description="the pinned read's receipt lands") == [
        ("knowledge.get", URI, USER, label)
    ]

    async def ledgered() -> list[tuple[Any, ...]]:
        return list(
            ch_client.query(
                "SELECT operation, run_id FROM loom.agent_events"
                " WHERE org = {org:String} AND transport = 'mcp'",
                parameters={"org": org},
            ).result_rows
        )

    assert await eventually(ledgered, description="the pinned read in the ledger") == [
        ("knowledge.get", label)
    ]

    async def session_run() -> list[tuple[Any, ...]]:
        return list(
            ch_client.query(
                "SELECT run_id, user_id, session_id FROM loom.agent_runs FINAL"
                " WHERE org = {org:String}",
                parameters={"org": org},
            ).result_rows
        )

    assert await eventually(session_run, description="the session's run row lands") == [
        (label, USER, session)
    ]


def _read_by_the_pages_statement(ch_client: Any, org: str, ns: str, run_id: str) -> list[Any]:
    """The (namespace, kind, item) of each row the statement of
    docs/architecture/read-receipts.md returns for the run, in item order."""
    rows = ch_client.query(
        statement_for_a_run_opened_over_mcp(),
        parameters={"org": org, "namespace": ns, "run": run_id},
    ).result_rows
    return sorted(row[:3] for row in rows)


@pytest.mark.asyncio
async def test_a_run_opened_over_mcp_is_read_by_the_receipts_made_while_it_was_open(
    control_plane_url: str, ch_client: Any
) -> None:
    """`run.begin` answers an id of its own. A read of the session that names no run is
    filed under the session's run, which the run's row records (a `session_run` the
    client sends is dropped); a read that names the run is filed under its id. The
    page's statement returns both, while the run is open and after it closed, and
    neither the session's read before the run opened nor its read after the run closed."""
    from server.tasks.domain.session_runs import session_run_id

    org, ns, session, subject = unique_org("mcp-begin"), "ns", uuid.uuid4().hex, _subject()
    token = _mint(org, ns, subject)
    label, forged = session_run_id(org, subject, session), "mcp-" + "0" * 40

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        memory_id = await _stored_fact(c, token, org, ns)
        await _op(c, token, session, "knowledge.get", namespace=ns, source_uri=URI)
        await asyncio.sleep(PAST_THE_SECOND)
        begun = await _op(
            c,
            token,
            session,
            "run.begin",
            namespace=ns,
            goal="say when the backup runs",
            metadata={"session_run": forged},
        )
        run_id = begun["run_id"]

        async def named_read() -> bool:
            note = await _op(
                c, token, session, "memory.get", namespace=ns, memory_key=NOTE, run_id=run_id
            )
            return bool(note["found"])

        await _op(c, token, session, "memory.get_by_id", memory_id=memory_id)
        await _op(
            c,
            token,
            session,
            "memory.set",
            namespace=ns,
            memory_key=NOTE,
            value=FACT,
            run_id=run_id,
        )
        await eventually(named_read, description="the run's own row reads back")

        async def read_while_open() -> list[Any]:
            read = _read_by_the_pages_statement(ch_client, org, ns, run_id)
            return read if len(read) == 2 else []

        still_open = await eventually(read_while_open, description="the open run's receipts")
        assert still_open == [(ns, "memory", KEY), (ns, "memory", NOTE)]
        await _op(
            c,
            token,
            session,
            "run.complete",
            namespace=ns,
            run_id=run_id,
            status="completed",
            memories_used=[KEY],
            metadata={"session_run": forged},
        )
        await asyncio.sleep(PAST_THE_SECOND)
        await _op(c, token, session, "knowledge.get", namespace=ns, source_uri=URI)
    assert run_id not in (label, forged)

    ((status, used, metadata),) = ch_client.query(
        "SELECT status, memories_used, metadata FROM loom.agent_runs FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND run_id = {run:String}",
        parameters={"org": org, "ns": ns, "run": run_id},
    ).result_rows
    assert (status, used) == ("completed", [KEY])
    # The session run the begin recorded, and the retain mode the close applied.
    closed = {"session_run": label, "retain": "keep"}
    assert json.loads(metadata) == closed
    # The ops that serve the row return the stored value.
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        got = await _http(c, token, "run.get", org=org, namespace=ns, run_id=run_id)
        listed = await _http(c, token, "run.list", org=org, namespace=ns, status="completed")
    assert got["run"]["metadata"] == closed
    assert [(r["run_id"], r["metadata"]) for r in listed["runs"]] == [(run_id, closed)]

    # Every receipt of the session first, so the statement is not run before the reads
    # it must leave out are stored.
    async def receipts() -> list[tuple[Any, ...]]:
        rows = ch_client.query(
            "SELECT kind, item_key, run_id FROM loom.read_receipts"
            " WHERE org = {org:String} AND session_id = {session:String} ORDER BY ts",
            parameters={"org": org, "session": session},
        ).result_rows
        named = [row for row in rows if row[2] == run_id]
        return list(rows) if named and len(rows) == 3 + len(named) else []

    stored = await eventually(receipts, description="the session's receipts land")
    assert (stored[0], stored[-1]) == (("document", URI, label), ("document", URI, label))
    assert set(stored[1:-1]) == {("memory", KEY, label), ("memory", NOTE, run_id)}

    read = _read_by_the_pages_statement(ch_client, org, ns, run_id)
    assert read == [(ns, "memory", KEY), (ns, "memory", NOTE)]


@pytest.mark.asyncio
async def test_a_run_opened_over_http_is_read_by_its_own_id(
    control_plane_url: str, ch_client: Any
) -> None:
    """A run opened over HTTP names no session run. Its reads are the ones sent with its
    id in `X-Loom-Run-Id`, which the page's statement returns; a read sent without the
    header is filed under no run."""
    org, ns = unique_org("http-run"), "ns"
    token = _mint(org, ns)
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        memory_id = await _stored_fact(c, token, org, ns)
        identity = {"org": org, "namespace": ns, "agent": "w"}
        begun = await _http(c, token, "run.begin", **identity, goal="say when the backup runs")
        run_id = begun["run_id"]
        await _http(c, token, "knowledge.get", org=org, namespace=ns, source_uri=URI)
        labelled = await c.post(
            "/v1/memory.get_by_id",
            json={"org": org, "memory_id": memory_id},
            headers={"Authorization": f"Bearer {token}", "X-Loom-Run-Id": run_id},
        )
        assert labelled.status_code == 200 and labelled.json()["found"], labelled.text[:400]
        await _http(c, token, "run.complete", org=org, namespace=ns, run_id=run_id, status="failed")

    ((metadata,),) = ch_client.query(
        "SELECT metadata FROM loom.agent_runs FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND run_id = {run:String}",
        parameters={"org": org, "ns": ns, "run": run_id},
    ).result_rows
    assert json.loads(metadata) == {"retain": "keep"}  # no session run: the close's mode alone

    async def read() -> list[Any]:
        return _read_by_the_pages_statement(ch_client, org, ns, run_id)

    assert await eventually(read, description="the run's receipt lands") == [(ns, "memory", KEY)]


async def _report(
    c: httpx.AsyncClient, token: str, session: str, ns: str, problem: str, **more: Any
) -> dict[str, Any]:
    """A missing-knowledge report filed in the MCP session: the tool's result, a refusal
    included."""
    return await _op_result(
        c,
        token,
        session,
        "knowledge.reports.submit",
        namespace=ns,
        kind="missing",
        problem=problem,
        **more,
    )


def _two_namespace_token(org: str, subject: str) -> str:
    """A writer on `home`, its default namespace, and on `team`."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject,
        org=org,
        namespaces=["home", "team"],
        roles=["writer"],
        ttl_seconds=900,
        is_service_account=True,
    )


@pytest.mark.asyncio
async def test_a_report_in_another_namespace_is_filed_without_the_sessions_run(
    control_plane_url: str, ch_client: Any
) -> None:
    """The session's run is filed in the token's default namespace, and a report's run is
    read in the report's namespace. A report in another namespace that names no run is
    filed with none: stamped with the session's run it is refused for a run its namespace
    does not hold. A run the caller names there is still refused, a memory written there
    still carries the session's run, and a report in the default namespace holds it."""
    from server.tasks.domain.session_runs import session_run_id

    org, session, subject = unique_org("mcp-report"), uuid.uuid4().hex, _subject()
    token = _two_namespace_token(org, subject)
    label = session_run_id(org, subject, session)
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        await _require_auth(c)
        await _memory_set(c, token, session, "team", "rv/fact/team")
        away = await _report(c, token, session, "team", "the team has no backup runbook")
        assert away["isError"] is False, away
        unknown = await _report(
            c, token, session, "team", "the team has no restore runbook", run_id="run-of-nobody"
        )
        assert unknown["isError"] is True
        assert "'run:run-of-nobody' was not found" in unknown["content"][0]["text"], unknown
        home = await _report(c, token, session, "home", "nobody wrote down the backup window")
        assert home["isError"] is False, home

    runs = ch_client.query(
        "SELECT namespace, run_id FROM loom.agent_runs FINAL WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    assert runs == [("home", label)]
    reports = ch_client.query(
        "SELECT namespace, run_id, evidence FROM loom.knowledge_reports FINAL"
        " WHERE org = {org:String} ORDER BY namespace",
        parameters={"org": org},
    ).result_rows
    assert [(ns, run, list(refs)) for ns, run, refs in reports] == [
        ("home", label, []),
        ("team", "", []),
    ]
    await _published_memories(ch_client, org, 1)
    stamped = ch_client.query(
        "SELECT namespace, run_id FROM loom.memory FINAL WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    assert stamped == [("team", label)]


@pytest.mark.asyncio
async def test_a_report_that_is_a_sessions_first_call_holds_the_sessions_run(
    control_plane_url: str, ch_client: Any
) -> None:
    """The run's row is written beside the session's first call. A report that is that
    call waits for the row, so its run is one its namespace holds when it is checked."""
    from server.tasks.domain.session_runs import session_run_id

    org, subject = unique_org("mcp-report-first"), _subject()
    token = _two_namespace_token(org, subject)
    sessions = [uuid.uuid4().hex for _ in range(4)]
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        await _require_auth(c)
        for session in sessions:
            first = await _report(c, token, session, "home", f"no runbook for {session}")
            assert first["isError"] is False, first

    held = ch_client.query(
        "SELECT run_id FROM loom.knowledge_reports FINAL WHERE org = {org:String} ORDER BY run_id",
        parameters={"org": org},
    ).result_rows
    assert held == sorted((session_run_id(org, subject, s),) for s in sessions)
