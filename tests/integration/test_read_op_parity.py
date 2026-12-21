"""Each read parity vector's call, against a running server, gets the same answer over
HTTP, the Python SDK, `loom call` and MCP, or the same refusal (`tests/read_parity.py`).

A module fixture writes the rows the requests name into a fresh org: the memory
`parity-note` and the document `parity/runbook.md`, and for `knowledge.query` the dataset
`parity/orders.csv`; the `knowledge.get` case writes a Slack thread with its turns. Every
leg reads with a viewer token of that one namespace, and the vector's org is replaced by
the fixture's. MCP answers in its own shape, so its leg is compared with the HTTP answer
after the server's MCP shaping; an op MCP keeps off answers `OP_NOT_ON_MCP` there instead.
An answer past the MCP reply ceiling is read page by page through its `cut.next`.

Skips without LOOM_BASE_URL (tests/integration/conftest.py); the `knowledge.query` and
`knowledge.get` cases also without LOOM_CH_HOST, since they write in this process.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from loom import Agent, cli
from loom.errors import LoomError

from server.knowledge.domain import slack
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.transport import lean_results
from server.transport.next_render import Listing, continuation_places, render_nexts
from tests.integration import _speakers
from tests.integration._in_process import run
from tests.integration._resources import ch_target, past_rate_limit_sync, unique_org
from tests.read_parity import IDENTITY, normalized, vectors

VECTORS = vectors()
NAMESPACE, AGENT = IDENTITY["namespace"], IDENTITY["agent"]
NOTE = "Deploys to the staging cluster run every Tuesday and Thursday."
RUNBOOK = f"# Release runbook\n\n{NOTE}\nRoll back with the previous image tag.\n"
ORDERS_URI = "parity/orders.csv"
ORDERS = b"team,amount\nplatform,120.50\nsearch,0.25\nplatform,4.75\n"
CHAT_TEAM, CHAT_CHANNEL, CHAT_MEMBER = "T0123ABCD", "C0123ABCD", "U0123ABCD"
CHAT_TS = "1796306640.000000"
_MCP_PROTOCOL = "2025-06-18"
_CLI_CODE = re.compile(r"\[([A-Z_]+)\]")

# A leg's outcome: ("answer", the answer) or ("refusal", the error code).
Outcome = tuple[str, Any]


def _mcp_op_shape(op: str) -> Callable[[dict[str, Any], dict[str, Any]], Any]:
    """The shape MCP gives the answer of an op whose tool answers through `mcp_op_result`."""
    output = OPERATIONS_BY_NAME[op].output_model

    def shape(answer: dict[str, Any], arguments: dict[str, Any]) -> Any:
        leaned = lean_results.mcp_op_result(op, answer, arguments, None, toolset="all")
        return lean_results.keep_coverage(output, answer, leaned)

    return shape


# The ops whose tool shapes the answer another way: `loom_search` reads the caller's home
# namespace, which for a token of one namespace is that one, and drops it from each hit.
_MCP_SHAPE: dict[str, Callable[[dict[str, Any], dict[str, Any]], Any]] = {
    "search.query": lambda answer, args: lean_results.lean_search_result(answer, args, NAMESPACE),
}
# The ops whose answer is past the MCP reply ceiling, by the list a cut shortens: each page
# names the next in `cut.next`, and the pages together list what HTTP answers.
_MCP_PAGED = {"ops.capabilities": "ops"}


@dataclass(frozen=True)
class Parity:
    base: str
    org: str
    writer: str = field(repr=False)
    viewer: str = field(repr=False)
    # The tools an MCP connection of the viewer lists under the `all` toolset.
    tools: frozenset[str] = field(repr=False)


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return past_rate_limit_sync(
        lambda: httpx.post(
            f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
        )
    )


def _mcp(
    base: str, token: str, method: str, params: dict[str, Any], session: str = ""
) -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        **({"Mcp-Session-Id": session} if session else {}),
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = past_rate_limit_sync(
        lambda: httpx.post(f"{base}/mcp?toolset=all", json=body, headers=headers, timeout=60)
    )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
    return r


def _session(base: str, token: str) -> str:
    """A new MCP session whose client name is the requests' agent, so the connection
    calls as that agent."""
    hello = {"protocolVersion": _MCP_PROTOCOL, "capabilities": {}, "clientInfo": {"name": AGENT}}
    return _mcp(base, token, "initialize", hello).headers["Mcp-Session-Id"]


@pytest.fixture(scope="module")
def parity(control_plane_url: str) -> Parity:
    from server.auth.jwt import mint_token

    org = unique_org("read-parity")

    def token(role: str) -> str:
        return mint_token(
            subject=f"parity-{role}", org=org, namespaces=[NAMESPACE], roles=[role], ttl_seconds=900
        )

    writer = token("writer")
    scope = {"org": org, "namespace": NAMESPACE}
    seed: list[tuple[str, dict[str, Any]]] = [
        ("memory.set", {**scope, "agent": AGENT, "memory_key": "parity-note", "value": {"text": NOTE}}),
        ("knowledge.add", {**scope, "source_uri": "parity/runbook.md", "title": "Release runbook", "content": RUNBOOK, "tags": ["parity"]}),
    ]  # fmt: skip
    for op, body in seed:
        r = _post(control_plane_url, writer, op, body)
        assert r.status_code == 200, f"{op}: {r.text[:300]}"
    viewer = token("viewer")
    session = _session(control_plane_url, viewer)
    listed = _mcp(control_plane_url, viewer, "tools/list", {}, session).json()["result"]["tools"]
    return Parity(control_plane_url, org, writer, viewer, frozenset(t["name"] for t in listed))


async def _run_ingest(org: str, ingestion_id: str) -> None:
    """Run the ingest job in this process: the server under test runs no workers."""
    from server.core.ch import get_client
    from server.knowledge.app import ingest_run
    from server.knowledge.store import ingestions

    ch = get_client()
    await ch.connect()
    try:
        row = await ingestions.get_ingestion(org, NAMESPACE, ingestion_id)
        assert row is not None and await ingest_run.take_and_run(row) is not None
    finally:
        await ch.disconnect()


@pytest.fixture(scope="module")
def dataset(parity: Parity) -> None:
    """`ORDERS` published as the dataset `knowledge.query` reads, as
    test_knowledge_query_live publishes one: it needs an extractor that reads CSV and the
    store the server writes to, where this process runs the job."""
    from server.knowledge.app.extractors import available_formats

    ch_target()
    if "csv" not in asyncio.run(available_formats()):
        pytest.skip("no configured document extractor declares csv")
    scope = {"org": parity.org, "namespace": NAMESPACE}
    upload = {**scope, "filename": "orders.csv", "sha256": hashlib.sha256(ORDERS).hexdigest()}
    up = past_rate_limit_sync(
        lambda: httpx.post(
            f"{parity.base}/v1/knowledge.upload",
            params=upload,
            content=ORDERS,
            headers={"Authorization": f"Bearer {parity.writer}"},
            timeout=60,
        )
    )
    assert up.status_code == 201, up.text
    ingest = {**scope, "upload_id": up.json()["upload_id"], "source_uri": ORDERS_URI}
    job = _post(parity.base, parity.writer, "knowledge.ingest", ingest)
    assert job.status_code == 200, job.text
    asyncio.run(_run_ingest(parity.org, job.json()["ingestion_id"]))


@pytest.fixture
def chat_thread(parity: Parity) -> None:
    """The Slack thread the `knowledge.get` vector reads with its turns: an app's alert
    carried by an attachment, then a person's reply. No op writes a turn map, so this
    process writes the thread as the Slack sync does."""
    ch_target()
    alert = {
        "ts": CHAT_TS,
        "thread_ts": CHAT_TS,
        "subtype": "bot_message",
        "bot_id": "B0123ALRT",
        "bot_profile": {"name": "Monitor"},
        "text": "",
        "attachments": [
            {"title": "Disk usage high", "fields": [{"title": "Host", "value": "db-1"}]}
        ],
    }
    reply = {"ts": "1796306940.000000", "thread_ts": CHAT_TS, "user": CHAT_MEMBER, "text": "on it"}
    uri = run(
        lambda: _speakers.rendered_thread(
            _speakers.source(parity.org, NAMESPACE, "chat", "slack"),
            [alert, reply],
            {CHAT_MEMBER: slack.Person(CHAT_MEMBER, "Ana Lima")},
            team=CHAT_TEAM,
            channel=CHAT_CHANNEL,
            channel_name="ops",
        )
    )
    assert uri == VECTORS["knowledge.get"]["request"]["source_uri"]


def _http(p: Parity, op: str, body: dict[str, Any]) -> tuple[int, Any]:
    r = _post(p.base, p.viewer, op, body)
    return r.status_code, r.json()


def _sdk(p: Parity, op: str, body: dict[str, Any]) -> Outcome:
    async def call() -> Outcome:
        async with Agent(
            org=p.org, namespace=NAMESPACE, agent=AGENT, api_key=p.viewer, base_url=p.base
        ) as agent:
            try:
                return "answer", await agent.call(op, body)
            except LoomError as e:
                return "refusal", e.code

    return asyncio.run(call())


def _cli(p: Parity, op: str, body: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> Outcome:
    capsys.readouterr()
    code = cli.main(["call", op, "--data", json.dumps(body), "--server", p.base])
    out, err = capsys.readouterr()
    if code == 0:
        return "answer", json.loads(out)
    assert code == 1, err
    named = _CLI_CODE.search(err)
    assert named is not None, err
    return "refusal", named.group(1)


def _mcp_call(p: Parity, op: str, body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The arguments MCP was sent and its `tools/call` result: through the op's own tool
    when the listing has it, else through `loom_op`. The body keeps its org: MCP fills a
    missing org from the connection, which for a code op is the code plane's."""
    tool = OPERATIONS_BY_NAME[op].mcp_tool_name
    args = dict(body)
    if tool == "loom_search":
        args.pop("namespace")
    params = (
        {"name": tool, "arguments": args}
        if tool in p.tools
        else {"name": "loom_op", "arguments": {"op": op, "arguments": args}}
    )
    session = _session(p.base, p.viewer)
    result = _mcp(p.base, p.viewer, "tools/call", params, session).json()["result"]
    return args, result


def _mcp_pages(p: Parity, first: dict[str, Any], key: str) -> dict[str, Any]:
    """The last page of an answer the MCP reply ceiling cut, read by following each page's
    `cut.next`, holding the items at `key` of every page."""
    assert first.get("cut", {}).get("reason") == "transport_ceiling", first.get("cut")
    page, items = first, list(first[key])
    while "cut" in page:
        call = page["cut"]["next"]
        # Through `loom_op` when the listing does not carry the op's own tool.
        sent = call["arguments"]["arguments"] if call["tool"] == "loom_op" else call["arguments"]
        assert page["next_cursor"] == sent["cursor"], page["cut"]
        session = _session(p.base, p.viewer)
        params = {"name": call["tool"], "arguments": call["arguments"]}
        result = _mcp(p.base, p.viewer, "tools/call", params, session).json()["result"]
        assert result["isError"] is False, result
        page = result["structuredContent"]
        items += page[key]
    return {**page, key: items}


@pytest.mark.parametrize("vector", list(VECTORS.values()), ids=list(VECTORS))
def test_every_leg_gives_the_same_answer(
    parity: Parity,
    vector: dict[str, Any],
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    op, asked = vector["op"], vector["request"]
    if op == "knowledge.query":
        request.getfixturevalue("dataset")
    if op == "knowledge.get":
        request.getfixturevalue("chat_thread")
    body = {**asked, "org": parity.org} if "org" in asked else dict(asked)
    volatile = vector.get("volatile", [])
    monkeypatch.setenv("LOOM_API_KEY", parity.viewer)

    status, answered = _http(parity, op, body)
    http: Outcome
    if "refusal" in vector:
        refusal = vector["refusal"]
        http = ("refusal", answered["detail"]["code"])
        assert (status, http[1]) == (refusal["status"], refusal["code"]), answered
    else:
        assert status == 200, answered
        OPERATIONS_BY_NAME[op].output_model.model_validate(answered)
        http = ("answer", answered)
    legs = {"http": http, "sdk": _sdk(parity, op, body), "cli": _cli(parity, op, body, capsys)}
    seen = {name: (kind, normalized(value, volatile)) for name, (kind, value) in legs.items()}
    assert seen == dict.fromkeys(legs, seen["http"])

    args, result = _mcp_call(parity, op, body)
    shown = result["structuredContent"]
    if op in _MCP_HIDDEN_OPS:
        assert result["isError"] is True and shown["code"] == "OP_NOT_ON_MCP", result
    elif "refusal" in vector:
        assert result["isError"] is True and shown["code"] == http[1], result
    else:
        assert result["isError"] is False, result
        if op in _MCP_PAGED:
            shown = _mcp_pages(parity, shown, _MCP_PAGED[op])
        shaped = _MCP_SHAPE.get(op, _mcp_op_shape(op))(answered, args)
        # Each continuation as the `all` listing calls it.
        listing = Listing(transport="mcp", tools=parity.tools, writes=True)
        shaped = render_nexts(shaped, continuation_places(op), lambda: listing)
        assert normalized(shown, volatile) == normalized(shaped, volatile)
