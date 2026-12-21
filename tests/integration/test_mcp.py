"""MCP transport — JSON-RPC over HTTP at /mcp."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


def _writer_token() -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject="mcp-test",
        org="test",
        namespaces=["*"],
        roles=["writer"],
        ttl_seconds=300,
    )


async def _post(base_url: str, payload: dict | list, bearer: str | None) -> httpx.Response:
    """Raw JSON-RPC POST to /mcp; `bearer=None` sends no Authorization header."""
    headers = {"Authorization": f"Bearer {bearer}"} if bearer is not None else {}
    async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as c:
        return await c.post("/mcp", json=payload, headers=headers)


async def _rpc(base_url: str, payload: dict | list) -> dict | list:
    """JSON-RPC POST to /mcp with a writer-scoped bearer (org=test, ns=*)."""
    r = await _post(base_url, payload, _writer_token())
    assert r.status_code == 200, f"/mcp returned {r.status_code}: {r.text}"
    return r.json()


@pytest.mark.asyncio
async def test_initialize_handshake(control_plane_url: str) -> None:
    resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {}},
        },
    )
    assert resp["jsonrpc"] == "2.0"
    assert resp["id"] == 1
    result = resp["result"]
    assert result["protocolVersion"] == "2025-11-25"
    assert result["serverInfo"]["name"] == "loom"
    assert "tools" in result["capabilities"]


@pytest.mark.asyncio
async def test_tools_list_returns_all_operations(control_plane_url: str) -> None:
    resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
        },
    )
    tools = resp["result"]["tools"]
    names = {t["name"] for t in tools}

    # Derive the expected tool surface from the registry so it can't rot.
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.operations.toolsets import _MCP_CORE_OPS, _MCP_HIDDEN_OPS
    from server.settings import settings

    def _tool(op_name: str) -> str:
        return OPERATIONS_BY_NAME[op_name].mcp_tool_name

    visible_ops = set(OPERATIONS_BY_NAME) - set(_MCP_HIDDEN_OPS)
    if settings.mcp_toolset == "core":
        visible_ops &= set(_MCP_CORE_OPS)

    _SYNTHETIC_TOOLS = {"loom_activate", "loom_search", "loom_op"}
    want = {_tool(n) for n in visible_ops} | _SYNTHETIC_TOOLS
    assert names == want, (
        f"MCP tool-set drift ({settings.mcp_toolset}) — "
        f"extra: {sorted(names - want)}; missing: {sorted(want - names)}"
    )
    assert {"loom_memory_get", "loom_memory_set", "loom_activate", "loom_search"} <= names
    assert "loom_blacklist_add" in names
    assert "loom_knowledge_search" not in names  # use loom_search
    # A standing fact is memory.set with `pinned`; pin and lock run through loom_op.
    assert not {"loom_memory_pin", "loom_memory_lock"} & names

    for tool in tools:
        assert "inputSchema" in tool
        # The default (standard) profile carries no outputSchema;
        # `?schema_profile=full` is the opt-in for hosts that validate results.
        assert "outputSchema" not in tool
        assert tool["inputSchema"].get("type") == "object"


@pytest.mark.asyncio
async def test_tools_call_memory_set_then_get(control_plane_url: str) -> None:
    """Round-trip a memory write + read via MCP."""
    ns = f"mcp-{uuid.uuid4().hex[:8]}"

    set_resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "loom_memory_set",
                "arguments": {
                    "org": "test",
                    "namespace": ns,
                    "agent": "mcp-agent",
                    "memory_key": "via-mcp",
                    "memory_type": "semantic",
                    "value": {"client": "mcp", "version": 7},
                },
            },
        },
    )
    assert set_resp["result"]["isError"] is False
    set_struct = set_resp["result"]["structuredContent"]
    # MCP coerces ints > 2^53 to strings to survive JS-side JSON.parse.
    set_version = int(set_struct["version"])
    assert set_version > 0

    # GET
    get_resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "loom_memory_get",
                "arguments": {
                    "org": "test",
                    "namespace": ns,
                    "agent": "mcp-agent",
                    "memory_key": "via-mcp",
                },
            },
        },
    )
    get_struct = get_resp["result"]["structuredContent"]
    assert get_struct["found"] is True
    assert get_struct["value"] == {"client": "mcp", "version": 7}
    assert int(get_struct["version"]) == set_version


@pytest.mark.asyncio
async def test_tools_call_unknown_tool(control_plane_url: str) -> None:
    resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 30,
            "method": "tools/call",
            "params": {"name": "loom_does_not_exist", "arguments": {}},
        },
    )
    # Unknown tool surfaces as a tool-level error, not a JSON-RPC envelope error.
    assert "error" not in resp
    result = resp["result"]
    assert result["isError"] is True
    assert "not available" in result["structuredContent"]["error"]
    assert result["structuredContent"]["tool"] == "loom_does_not_exist"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "has_example"),
    [
        pytest.param({}, True, id="bearer-scope"),
        pytest.param({"org": "test"}, False, id="explicit-scope"),
    ],
)
async def test_tools_call_invalid_arguments(
    control_plane_url: str, arguments: dict[str, str], has_example: bool
) -> None:
    """Missing fields yield a tool error. Retry templates rely on bearer scope."""
    resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 31,
            "method": "tools/call",
            "params": {"name": "loom_memory_set", "arguments": arguments},
        },
    )
    result = resp["result"]
    assert result["isError"] is True
    feedback = result["structuredContent"]
    assert feedback["errors"]
    assert set(feedback["required"]) == {"memory_key", "value"}
    text = result["content"][0]["text"]
    assert "loom_memory_set" in text or "memory.set" in text
    assert "required:" in text
    assert ("example:" in text) is has_example
    if has_example:
        assert set(feedback["example"]) == {"memory_key", "value"}
    else:
        assert "example" not in feedback


@pytest.mark.asyncio
async def test_method_not_found(control_plane_url: str) -> None:
    resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 40,
            "method": "does/not/exist",
        },
    )
    assert resp["error"]["code"] == -32601


@pytest.mark.asyncio
async def test_initialized_notification_is_202_empty(control_plane_url: str) -> None:
    """`notifications/initialized` has no response per JSON-RPC; Streamable HTTP
    answers it with 202 Accepted and an empty body."""
    r = await _post(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",  # notifications have NO id
        },
        _writer_token(),
    )
    assert r.status_code == 202, f"/mcp returned {r.status_code}: {r.text}"
    assert r.content == b""


@pytest.mark.asyncio
async def test_garbage_bearer_is_401_with_challenge(control_plane_url: str) -> None:
    """An invalid bearer is an HTTP 401 with an RFC 6750
    challenge, and the JSON-RPC error frame echoes the request id (never null —
    MCP's `JSONRPCError.id` is string | number). Skips (via the fixture) when
    the deployment runs auth-off or `mcp_auth_mode=open`."""
    r = await _post(
        control_plane_url,
        {"jsonrpc": "2.0", "id": 8500, "method": "initialize", "params": {}},
        "garbage",
    )
    if r.status_code == 200 and "result" in r.json():
        pytest.skip("deployment accepts unauthenticated MCP (auth off or open mode)")
    assert r.status_code == 401, f"/mcp returned {r.status_code}: {r.text}"
    wa = r.headers.get("WWW-Authenticate", "")
    assert wa.startswith('Bearer realm="loom"'), wa
    assert 'error="invalid_token"' in wa, wa
    body = r.json()
    assert body["id"] == 8500
    assert body["error"]["code"] == -32600


@pytest.mark.asyncio
async def test_batch_request(control_plane_url: str) -> None:
    """JSON-RPC batch: server returns an array of responses."""
    resp = await _rpc(
        control_plane_url,
        [
            {
                "jsonrpc": "2.0",
                "id": 50,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            {"jsonrpc": "2.0", "id": 51, "method": "tools/list"},
        ],
    )
    assert isinstance(resp, list)
    assert len(resp) == 2
    assert resp[0]["id"] == 50 and "result" in resp[0]
    assert resp[1]["id"] == 51 and "tools" in resp[1]["result"]


@pytest.mark.asyncio
async def test_tools_call_blocks_lifecycle(control_plane_url: str) -> None:
    """Blocks self-edit via MCP: profile_set → append → replace."""
    ns = f"mcp-blk-{uuid.uuid4().hex[:8]}"
    agent = "mcp-block-agent"

    set_resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 60,
            "method": "tools/call",
            "params": {
                "name": "loom_profile_set",
                "arguments": {
                    "org": "test",
                    "namespace": ns,
                    "agent": agent,
                    "label": "persona",
                    "value": "MCP-tested persona",
                    "char_limit": 1024,
                },
            },
        },
    )
    assert set_resp["result"]["isError"] is False
    set_struct = set_resp["result"]["structuredContent"]
    assert set_struct["label"] == "persona"
    assert set_struct["char_limit"] == 1024
    # value_length = len(json.dumps("MCP-tested persona")) = 20
    assert set_struct["value_length"] == 20

    append_resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 61,
            "method": "tools/call",
            "params": {
                "name": "loom_profile_append",
                "arguments": {
                    "org": "test",
                    "namespace": ns,
                    "agent": agent,
                    "label": "persona",
                    "addition": "Loves columnar databases.",
                },
            },
        },
    )
    assert append_resp["result"]["isError"] is False
    append_struct = append_resp["result"]["structuredContent"]
    assert append_struct["char_limit"] == 1024
    assert append_struct["value_length"] == 47

    replace_resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 62,
            "method": "tools/call",
            "params": {
                "name": "loom_profile_replace",
                "arguments": {
                    "org": "test",
                    "namespace": ns,
                    "agent": agent,
                    "label": "persona",
                    "old": "columnar databases",
                    "new": "ClickHouse specifically",
                },
            },
        },
    )
    assert replace_resp["result"]["isError"] is False
    replace_struct = replace_resp["result"]["structuredContent"]
    assert replace_struct["char_limit"] == 1024
    # "ClickHouse specifically" (23) replaces "columnar databases" (18) → +5
    assert replace_struct["value_length"] == 52

    # Blocks are stored as memory rows, so loom_memory_get reads them back.
    get_resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 63,
            "method": "tools/call",
            "params": {
                "name": "loom_memory_get",
                "arguments": {
                    "org": "test",
                    "namespace": ns,
                    "agent": agent,
                    "memory_key": "persona",
                },
            },
        },
    )
    get_struct = get_resp["result"]["structuredContent"]
    assert get_struct["found"] is True
    assert get_struct["value"] == "MCP-tested persona\nLoves ClickHouse specifically."
    assert get_struct["char_limit"] == 1024


@pytest.mark.asyncio
async def test_tools_call_blocks_replace_refuses_missing_substring(
    control_plane_url: str,
) -> None:
    """blocks.replace on an absent substring → 422 SUBSTRING_NOT_FOUND, no silent no-op."""
    ns = f"mcp-blk-{uuid.uuid4().hex[:8]}"
    agent = "mcp-block-agent"

    await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 70,
            "method": "tools/call",
            "params": {
                "name": "loom_profile_set",
                "arguments": {
                    "org": "test",
                    "namespace": ns,
                    "agent": agent,
                    "label": "persona",
                    "value": "Stable persona text.",
                    "char_limit": 512,
                },
            },
        },
    )

    resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 71,
            "method": "tools/call",
            "params": {
                "name": "loom_profile_replace",
                "arguments": {
                    "org": "test",
                    "namespace": ns,
                    "agent": agent,
                    "label": "persona",
                    "old": "absolutely-not-there",
                    "new": "anything",
                },
            },
        },
    )
    # A handler 4xx is a refusal — an isError result whose
    # structuredContent carries the code and status, not a JSON-RPC error.
    assert "error" not in resp, f"expected a result, got: {resp}"
    result = resp["result"]
    assert result["isError"] is True
    body = result["structuredContent"]
    assert body["status"] == 422
    assert body["code"] == "SUBSTRING_NOT_FOUND" or "not found" in body["message"].lower()


@pytest.mark.asyncio
async def test_loom_activate_emits_agent_events(control_plane_url: str, ch_client) -> None:
    """A successful loom_activate (synthetic tool) emits an agent_events row."""
    resp = await _rpc(
        control_plane_url,
        {
            "jsonrpc": "2.0",
            "id": 80,
            "method": "tools/call",
            "params": {"name": "loom_activate", "arguments": {}},
        },
    )
    assert resp["result"]["isError"] is False
    primer = resp["result"]["structuredContent"]["primer"]
    assert "Loom-first mode active" in primer

    async def _activate_rows() -> list:
        return ch_client.query(
            """
            SELECT operation, success
            FROM loom.agent_events
            WHERE operation = 'loom_activate'
              AND ts > now() - INTERVAL 30 SECOND
              AND success = true
            ORDER BY ts DESC
            LIMIT 1
            """
        ).result_rows

    # The event emitter buffers; poll for the flush instead of guessing its interval.
    await eventually(_activate_rows, description="a loom_activate agent_events row")


_REQUEST_ID_LINE = re.compile(r"Request id: ([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")


async def _session_call(
    c: httpx.AsyncClient, token: str, session: str, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """One `tools/call` of an MCP session, answered with its result. A call the rate limit
    refuses waits the time the refusal names and is sent again."""
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    headers = {"Authorization": f"Bearer {token}", "Mcp-Session-Id": session}
    for _ in range(20):
        r = await past_rate_limit(lambda: c.post("/mcp", json=body, headers=headers))
        assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
        result: dict[str, Any] = r.json()["result"]
        refused = result["structuredContent"] if result.get("isError") else {}
        if refused.get("code") != "RATE_LIMITED":
            return result
        await asyncio.sleep(float(refused.get("retry_after_s") or 1))
    return result


async def _op(
    c: httpx.AsyncClient, token: str, session: str, op: str, **arguments: Any
) -> dict[str, Any]:
    """An op run through `loom_op`, answered with its structured result."""
    result = await _session_call(c, token, session, "loom_op", {"op": op, "arguments": arguments})
    assert result["isError"] is False, result
    structured: dict[str, Any] = result["structuredContent"]
    return structured


@pytest.mark.asyncio
async def test_an_agent_files_a_missing_report_from_an_abstained_search(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The default search abstains and shows the request id of its call; the agent files
    a missing-knowledge report through `loom_op` with that id and the verdict it read.
    Fails when the tool result shows no id, when the id is not one a report accepts, or
    when the report reads back another id or another run than the session's."""
    org, ns = unique_org("mcp-report"), "handbook"
    token = mint_test_token(org=org, namespaces=[ns], subject="rita", is_service_account=False)
    session = uuid.uuid4().hex
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        found = await _session_call(
            c, token, session, "loom_search", {"query": "zebra migration in Kenya", "namespace": ns}
        )
        text, answer = found["content"][0]["text"], found["structuredContent"]
        memory = answer["memory"]
        assert memory["abstain"] is True and memory["abstain_code"], memory
        shown = _REQUEST_ID_LINE.fullmatch(text.splitlines()[-1])
        assert shown is not None, text
        request_id = shown.group(1)
        assert answer["request_id"] == request_id
        verdict = {
            "request_id": request_id,
            "op": "search.query",
            "abstain_code": memory["abstain_code"],
            "term_leg": memory["term_leg"],
            "retrieval_risk": memory["retrieval_risk"],
        }
        filed = await _op(
            c,
            token,
            session,
            "knowledge.reports.submit",
            namespace=ns,
            kind="missing",
            problem="No page on zebra migration.",
            search=verdict,
        )
        got = await _op(
            c, token, session, "knowledge.reports.get", namespace=ns, report_id=filed["report_id"]
        )
    report = got["report"]
    assert got["found"] is True and report["kind"] == "missing"
    assert {k: report["search"][k] for k in verdict} == verdict
    assert report["search"]["client_reported"] is True
    # The search's own row carries that id: it is the id of the call, not one made for show.
    assert await _recorded_ops(ch_client, org, request_id) == ["search.query"]
    runs = ch_client.query(
        "SELECT run_id FROM loom.agent_runs FINAL WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": ns},
    ).result_rows
    assert runs == [(report["run_id"],)]


async def _recorded_ops(ch_client: Any, org: str, request_id: str) -> list[str]:
    """The operations the event log holds under one request id, once the row has landed."""

    async def rows() -> list[str]:
        return [
            row[0]
            for row in ch_client.query(
                "SELECT DISTINCT operation FROM loom.agent_events"
                " WHERE org = {org:String} AND request_id = {rid:String}",
                parameters={"org": org, "rid": request_id},
            ).result_rows
        ]

    return await eventually(rows, description="the search's event row")


@pytest.mark.asyncio
async def test_a_report_filed_from_a_search_of_two_namespaces_shows_an_administrator_one(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The default search reads two namespaces and answers at a high retrieval risk, so it
    shows its request id; the report is filed in the first namespace with the hits of
    both. Fails when an administrator of the first, who holds no grant on the second,
    reads the second's key in the report."""
    org, first, second = unique_org("mcp-report-two"), "desk", "vault"
    own_key, other_key = "refunds/monthly", "refunds/annual"

    def person(subject: str, namespaces: list[str], role: str) -> str:
        return mint_test_token(
            org=org, namespaces=namespaces, roles=[role], subject=subject, is_service_account=False
        )

    reporter, admin = person("rita", [first, second], "writer"), person("adam", [first], "admin")
    session = uuid.uuid4().hex
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        for namespace, key, days in ((first, own_key, 14), (second, other_key, 30)):
            value = f"Refunds of the {namespace} plan are paid within {days} days."
            saved = await _session_call(
                c,
                reporter,
                session,
                "loom_memory_set",
                {"namespace": namespace, "memory_key": key, "value": value},
            )
            assert saved["isError"] is False, saved

        async def both_served() -> dict[str, Any] | None:
            found = await _session_call(
                c, reporter, session, "loom_search", {"query": "refunds", "namespace": first}
            )
            served = {hit["memory_key"] for hit in found["structuredContent"]["memory"]["results"]}
            return found if {own_key, other_key} <= served else None

        found = await eventually(both_served, description="one search to serve both rows")
        answer = found["structuredContent"]
        assert answer["memory"]["retrieval_risk"] == "high", answer["memory"]
        request_id = answer["request_id"]
        assert found["content"][0]["text"].endswith(f"\nRequest id: {request_id}")
        hits = [
            {"kind": "memory", "key": hit["memory_key"]}
            for hit in answer["memory"]["results"]
            if hit["memory_key"] in (own_key, other_key)
        ]
        search = {
            "request_id": request_id,
            "op": "search.query",
            "retrieval_risk": "high",
            "hits": hits,
        }
        filed = await _op(
            c,
            reporter,
            session,
            "knowledge.reports.submit",
            namespace=first,
            kind="missing",
            problem="No refund policy for the two-year plan.",
            search=search,
        )
        report_id = filed["report_id"]
        # Positive control: the reporter reads back both hits they sent.
        mine = await _op(
            c, reporter, session, "knowledge.reports.get", namespace=first, report_id=report_id
        )
        assert {hit["key"] for hit in mine["report"]["search"]["hits"]} == {own_key, other_key}
        theirs = await _session_call(
            c,
            admin,
            uuid.uuid4().hex,
            "loom_op",
            {
                "op": "knowledge.reports.get",
                "arguments": {"namespace": first, "report_id": report_id},
            },
        )
    assert theirs["isError"] is False, theirs
    served = theirs["structuredContent"]["report"]["search"]
    assert served["request_id"] == request_id
    assert [hit["key"] for hit in served["hits"]] == [own_key]
    assert other_key not in json.dumps(theirs)


@pytest.mark.asyncio
async def test_scoped_token_lists_access_instead_of_memberships(
    control_plane_url: str,
    mint_test_token: Any,
) -> None:
    from server.auth.jwt import mint_token

    org = unique_org("mcp-access")
    session = uuid.uuid4().hex

    owner = mint_test_token(
        org=org,
        namespaces=["demo", "local"],
        roles=["admin"],
        subject="alice",
        is_service_account=False,
    )

    scoped = mint_token(
        subject="alice",
        org=org,
        namespaces=["demo"],
        roles=[],
        ns_roles={"demo": "writer"},
        ttl_seconds=600,
        is_service_account=False,
    )

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        for namespace in ("demo", "local"):
            response = await c.post(
                "/v1/namespace.register",
                headers={"Authorization": f"Bearer {owner}"},
                json={
                    "org": org,
                    "namespace": namespace,
                    "owner_email": "alice",
                },
            )
            assert response.status_code == 200, response.text

        mine = await _op(c, scoped, session, "namespace.list_mine", org=org)

        memberships = {row["namespace"]: row["role"] for row in mine["rows"]}

        assert memberships["demo"] == "admin"
        assert memberships["local"] == "admin"

        accessible = await _op(c, scoped, session, "namespace.list_accessible", org=org)

        assert accessible["rows"] == [{"namespace": "demo", "role": "writer"}]
        assert accessible.get("wildcard_role") is None

        await _op(
            c,
            scoped,
            session,
            "memory.list",
            org=org,
            namespace="demo",
            count_only=True,
        )

        denied = await _session_call(
            c,
            scoped,
            session,
            "loom_op",
            {
                "op": "memory.list",
                "arguments": {
                    "org": org,
                    "namespace": "local",
                    "count_only": True,
                },
            },
        )

        assert denied["isError"] is True

        body = denied["structuredContent"]
        assert body["code"] == "NAMESPACE_NOT_ACCESSIBLE"
        assert "namespace.list_accessible" in body["next"]
