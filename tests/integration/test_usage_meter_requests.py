"""The usage meter over the wire: what a request adds to `loom.usage_meter` when the server
answers it over HTTP and MCP. A refused call adds nothing to any org; an admitted one that
succeeds adds one under its token's org.

Every call is made first, then the test waits until each web process has flushed what it
counted: with the flush interval set to its minimum, a process flushes every increment
within one interval of the moment it adopted the new interval."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from tests.integration._eventually import overrides_adopted_sync, wait_until
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

_INTERVAL_S = 10
_READ = """
SELECT meter, sum(v) AS value
FROM
(
    SELECT meter, argMax(value, version) AS v
    FROM loom.usage_meter
    WHERE org = {org:String}
    GROUP BY org, day, meter, process
)
GROUP BY meter
"""


def _metered(org: str) -> dict[str, int]:
    client = ch_client_from_env()
    try:
        rows = client.query(_READ, parameters={"org": org}).result_rows
    finally:
        client.close()
    return {meter: int(value) for meter, value in rows}


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _set(org: str, ns: str, key: str, value: str) -> dict[str, Any]:
    return {"org": org, "namespace": ns, "agent": "a", "memory_key": key, "value": value}


def _mcp(c: httpx.Client, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    call = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    r = c.post("/mcp", json=call, headers=_headers(token))
    assert r.status_code == 200, r.text
    return r.json()


def _mcp_ok(answer: dict[str, Any]) -> bool:
    return "result" in answer and answer["result"].get("isError") is False


def _mcp_code(answer: dict[str, Any]) -> str:
    """The refusal code of an MCP answer, from its structured result or its error."""
    if "error" in answer:
        data = answer["error"].get("data") or {}
        return str(data.get("code") or answer["error"].get("message", ""))
    return str((answer["result"].get("structuredContent") or {}).get("code", ""))


class _Calls:
    """What the module sent: per case, the org to read and the meters it must hold."""

    def __init__(self) -> None:
        self.expected: dict[str, tuple[str, dict[str, int]]] = {}  # case -> (org, meters)
        self.skipped: dict[str, str] = {}


def _in_progress(org: str, client_key: str, send: Any) -> Any:
    """Run `send()` while this process holds the in-progress claim of `client_key` for
    the test token's memory.set, as a first request still running would."""
    from server.core import idempotency, leases
    from server.core.ch import CHClient

    async def go() -> Any:
        ch = CHClient()
        await ch.connect()
        try:
            key = idempotency.scope(
                client_key,
                org=org,
                subject="test-suite",
                operation="memory.set",
                pinned_user="",
                filed_under=org,
            ).key
            claim = await leases.take(f"idem:{key}", ttl_s=60, ch=ch, expect_free=True)
            assert claim is not None
            try:
                return await asyncio.to_thread(send)
            finally:
                await claim.release()
        finally:
            await ch.disconnect()

    return asyncio.run(go())


def _idempotency_over_http(c: httpx.Client, mint: Any, calls: _Calls) -> None:
    org, ns = unique_org("meter-idem-http"), "n"
    token = mint(org=org)
    key = str(uuid.uuid4())
    first = c.post(
        "/v1/memory.set",
        json=_set(org, ns, "k", "first"),
        headers={**_headers(token), "Idempotency-Key": key},
    )
    assert first.status_code == 200, first.text
    replay = c.post(
        "/v1/memory.set",
        json=_set(org, ns, "k", "first"),
        headers={**_headers(token), "Idempotency-Key": key},
    )
    assert replay.status_code == 200 and replay.headers.get("X-Idempotent-Replay") == "true"
    conflict = c.post(
        "/v1/memory.set",
        json=_set(org, ns, "k", "other"),
        headers={**_headers(token), "Idempotency-Key": key},
    )
    assert conflict.json()["detail"]["code"] == "IDEMPOTENT_CONFLICT", conflict.text
    held = str(uuid.uuid4())
    running = _in_progress(
        org,
        held,
        lambda: c.post(
            "/v1/memory.set",
            json=_set(org, ns, "k2", "v"),
            headers={**_headers(token), "Idempotency-Key": held},
        ),
    )
    assert running.json()["detail"]["code"] == "IDEMPOTENT_IN_PROGRESS", running.text
    calls.expected["idempotency_http"] = (org, {"requests.write": 1})


def _idempotency_over_mcp(c: httpx.Client, mint: Any, calls: _Calls) -> None:
    org, ns = unique_org("meter-idem-mcp"), "n"
    token = mint(org=org)
    key = str(uuid.uuid4())
    body = {**_set(org, ns, "k", "first"), "_idempotency_key": key}
    assert _mcp_ok(_mcp(c, token, "loom_memory_set", dict(body)))
    replay = _mcp(c, token, "loom_memory_set", dict(body))
    assert _mcp_ok(replay) and replay["result"]["_meta"]["idempotentReplay"] is True
    other = {**_set(org, ns, "k", "other"), "_idempotency_key": key}
    assert _mcp_code(_mcp(c, token, "loom_memory_set", other)) == "IDEMPOTENT_CONFLICT"
    held = str(uuid.uuid4())
    running = _in_progress(
        org,
        held,
        lambda: _mcp(
            c, token, "loom_memory_set", {**_set(org, ns, "k2", "v"), "_idempotency_key": held}
        ),
    )
    assert _mcp_code(running) == "IDEMPOTENT_IN_PROGRESS", running
    calls.expected["idempotency_mcp"] = (org, {"requests.write": 1})


def _rate_limited(base_url: str, mint: Any, calls: _Calls) -> None:
    """Past knowledge.add's burst (10 per namespace), only the calls served are billed,
    over HTTP (a 429) and MCP (RATE_LIMITED), each in a namespace of its own."""
    org = unique_org("meter-rl")
    token = mint(org=org)

    def add(ns: str, i: int) -> dict[str, Any]:
        return {"org": org, "namespace": ns, "content": "x", "source_uri": f"src://{i}", "tags": []}

    def mcp(ns: str, i: int) -> dict[str, Any]:
        arguments = {"op": "knowledge.add", "arguments": add(ns, i)}
        return {
            "jsonrpc": "2.0",
            "id": uuid.uuid4().hex,
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": arguments},
        }

    async def flood() -> tuple[list[int], list[dict[str, Any]]]:
        http_ns, mcp_ns = (f"rl-{uuid.uuid4().hex[:8]}" for _ in range(2))
        async with httpx.AsyncClient(base_url=base_url, timeout=60.0, headers=_headers(token)) as c:
            over_http = [c.post("/v1/knowledge.add", json=add(http_ns, i)) for i in range(40)]
            over_mcp = [c.post("/mcp", json=mcp(mcp_ns, i)) for i in range(40)]
            http_answers = await asyncio.gather(*over_http)
            mcp_answers = await asyncio.gather(*over_mcp)
        assert all(r.status_code == 200 for r in mcp_answers), mcp_answers
        return [r.status_code for r in http_answers], [r.json() for r in mcp_answers]

    statuses, answers = asyncio.run(flood())
    # Any other refusal (a store short of memory under the flood) bills nothing either.
    assert 429 in statuses, statuses
    assert "RATE_LIMITED" in [_mcp_code(a) for a in answers], answers
    served = statuses.count(200) + sum(_mcp_ok(a) for a in answers)
    calls.expected["rate_limited"] = (org, {"requests.write": served})


def _handler_refused(c: httpx.Client, mint: Any, calls: _Calls) -> None:
    """A call admitted and then answered 4xx by its handler (a source no namespace holds)
    bills nothing; the write beside it shows the org's calls were metered."""
    org, ns = unique_org("meter-4xx"), "n"
    token = mint(org=org)
    r = c.post("/v1/memory.set", json=_set(org, ns, "k", "v"), headers=_headers(token))
    assert r.status_code == 200, r.text
    missing = {"org": org, "namespace": ns, "name": "missing"}
    r = c.post("/v1/knowledge.source.inspect", json=missing, headers=_headers(token))
    assert r.status_code == 404 and r.json()["detail"]["code"] == "SOURCE_NOT_FOUND", r.text
    inspect = {"op": "knowledge.source.inspect", "arguments": missing}
    assert _mcp_code(_mcp(c, token, "loom_op", inspect)) == "SOURCE_NOT_FOUND"
    calls.expected["handler_4xx"] = (org, {"requests.write": 1})


def _marked(c: httpx.Client, mint: Any, calls: _Calls) -> None:
    """A request marked private (it read a connected source's registration) is billed,
    though its ledger row goes to the private event table and not through the emitter."""
    from server.knowledge.app import connected_accounts as accounts
    from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
    from server.knowledge.store import sources

    org, ns = unique_org("meter-marked"), "team"
    source = KnowledgeSource(
        org=org,
        namespace=ns,
        name="notes",
        kind="gdrive",
        source_id=str(uuid.uuid4()),
        access=MIRRORED_ACCESS,
        credential_mode="connected",
        owner_subject="someone-else",
        # Minted as an account's is: `loom reconcile` stops on any other connection id.
        connection_id=accounts._next_connection(),
    )

    async def register() -> None:
        from server.core.ch import CHClient

        ch = CHClient()
        await ch.connect()
        try:
            await sources.insert_source(source, ch=ch)
        finally:
            await ch.disconnect()

    asyncio.run(register())
    token = mint(org=org)
    listed = {"org": org, "namespace": ns}
    r = c.post("/v1/knowledge.source.list", json=listed, headers=_headers(token))
    assert r.status_code == 200 and r.json().get("mirrored") is True, r.text
    answer = _mcp(c, token, "loom_op", {"op": "knowledge.source.list", "arguments": listed})
    assert _mcp_ok(answer), answer
    calls.expected["marked"] = (org, {"requests.read": 2})


def _read_scope_refused(c: httpx.Client, mint: Any, calls: _Calls) -> None:
    """A token pinned to user u1 is refused a read as u2, over both transports."""
    org, ns = unique_org("meter-scope"), "n"
    token = mint(org=org, read_scope="own_user", read_user_id="u1")
    search = {"org": org, "namespace": ns, "query": "anything", "top_k": 1}
    for user, status in (("u1", 200), ("u2", 403)):
        r = c.post("/v1/memory.search", json={**search, "user_id": user}, headers=_headers(token))
        assert r.status_code == status, r.text
    get = {"org": org, "namespace": ns, "agent": "a", "memory_key": "k"}
    for user, served in (("u1", True), ("u2", False)):
        answer = _mcp(c, token, "loom_memory_get", {**get, "user_id": user})
        assert _mcp_ok(answer) is served, answer
    calls.expected["read_scope"] = (org, {"requests.search": 1, "requests.read": 1})


def _policy_refused(c: httpx.Client, mint: Any, calls: _Calls) -> None:
    org, ns = unique_org("meter-policy"), f"p-{uuid.uuid4().hex[:6]}"
    admin = mint(org=org, roles=("admin",))
    mode = c.post("/v1/policy.list", json={"org": org, "namespace": ns}, headers=_headers(admin))
    assert mode.status_code == 200, mode.text
    if mode.json()["mode"] != "enforce":
        # CI runs this file on a server that enforces (`.github/workflows/ci.yml`).
        assert os.environ.get("LOOM_POLICY_MODE") != "enforce", "the server does not enforce"
        calls.skipped["policy"] = "the server's policy_mode is not enforce"
        return
    rule = {
        "policy_id": "read-before-write",
        "effect": "require",
        "actions": ["memory.set"],
        "condition": {"op": "formerly", "within": "1h", "operation": ["memory.get"]},
    }
    r = c.post(
        "/v1/policy.set", json={"org": org, "namespace": ns, **rule}, headers=_headers(admin)
    )
    assert r.status_code == 200, r.text
    writer = mint(org=org)
    r = c.post("/v1/memory.set", json=_set(org, ns, "k", "v"), headers=_headers(writer))
    assert r.json()["detail"]["code"] == "POLICY_FORBIDDEN", r.text
    answer = _mcp(c, writer, "loom_memory_set", _set(org, ns, "k", "v"))
    assert _mcp_code(answer) == "POLICY_FORBIDDEN", answer
    # policy.list (a read) and policy.set (an admin call) are billed; neither refused write is.
    calls.expected["policy"] = (org, {"requests.read": 1, "requests.admin": 1})


def _other_org_refused(c: httpx.Client, mint: Any, calls: _Calls) -> None:
    """A token of one org naming another is refused, and neither org is billed for it."""
    mine, theirs = unique_org("meter-mine"), unique_org("meter-theirs")
    token = mint(org=mine)
    r = c.post("/v1/memory.set", json=_set(theirs, "n", "k", "v"), headers=_headers(token))
    assert r.status_code == 403, r.text
    assert not _mcp_ok(_mcp(c, token, "loom_memory_set", _set(theirs, "n", "k", "v")))
    r = c.post("/v1/memory.set", json=_set(mine, "n", "k", "v"), headers=_headers(token))
    assert r.status_code == 200, r.text
    calls.expected["other_org_caller"] = (mine, {"requests.write": 1})
    calls.expected["other_org_named"] = (theirs, {})


def _platform_admin_elsewhere(c: httpx.Client, mint: Any, calls: _Calls) -> None:
    """A platform admin acting in another org is served and billed to neither org."""
    home, other = unique_org("meter-pa-home"), unique_org("meter-pa-other")
    token = mint(org=home, roles=("platform_admin",))
    r = c.post("/v1/memory.set", json=_set(other, "n", "k", "v"), headers=_headers(token))
    assert r.status_code == 200, r.text
    assert _mcp_ok(_mcp(c, token, "loom_memory_set", _set(other, "n", "k2", "v")))
    calls.expected["platform_admin_home"] = (home, {})
    calls.expected["platform_admin_acted_in"] = (other, {})


def _mint(*, org: str, roles: tuple[str, ...] = ("writer",), **claims: Any) -> str:
    from server.auth.jwt import mint_token

    return mint_token("test-suite", org, ["*"], list(roles), ttl_seconds=900, **claims)


@pytest.fixture(scope="module")
def calls(control_plane_url: str) -> Iterator[_Calls]:
    """Every case's calls, then one wait until every web process has flushed them."""
    tok = os.environ.get("LOOM_API_KEY")
    admin = _headers(tok) if tok else {}
    done = _Calls()
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        listed = c.post("/v1/admin/settings.list", json={}, headers=admin)
        assert listed.status_code == 200, listed.text
        # A loop may be asleep under the interval it read before the change.
        (old,) = [
            float(s["value"])
            for s in listed.json()["settings"]
            if s["name"] == "usage_meter_flush_interval_s"
        ]
        r = c.post(
            "/v1/admin/settings.set",
            json={"name": "usage_meter_flush_interval_s", "value": _INTERVAL_S},
            headers=admin,
        )
        try:
            assert r.status_code == 200, r.text
            overrides_adopted_sync()
            adopted = time.monotonic()
            _idempotency_over_http(c, _mint, done)
            _idempotency_over_mcp(c, _mint, done)
            _rate_limited(control_plane_url, _mint, done)
            _handler_refused(c, _mint, done)
            _marked(c, _mint, done)
            _read_scope_refused(c, _mint, done)
            _policy_refused(c, _mint, done)
            _other_org_refused(c, _mint, done)
            _platform_admin_elsewhere(c, _mint, done)

            def short() -> dict[str, dict[str, int]]:
                """The cases whose billed calls have not all landed, with what has."""
                got = {case: _metered(org) for case, (org, want) in done.expected.items() if want}
                return {case: m for case, m in got.items() if m != done.expected[case][1]}

            try:
                wait_until(
                    lambda: not short(),
                    max_wait=old + 60,
                    interval=2.0,
                    description="every billed call's meter row",
                )
            except AssertionError as e:
                raise AssertionError(f"not billed as expected: {short()}") from e
            # A loop asleep under the old interval wakes by then, and flushes every later
            # increment within one new interval: anything a refused call added has landed.
            settled = max(adopted + old, time.monotonic()) + 2 * _INTERVAL_S
            time.sleep(max(0.0, settled - time.monotonic()))
            yield done
        finally:
            c.post(
                "/v1/admin/settings.set",
                json={"name": "usage_meter_flush_interval_s", "clear": True},
                headers=admin,
            )


_CASES = [
    "idempotency_http",
    "idempotency_mcp",
    "rate_limited",
    "handler_4xx",
    "marked",
    "read_scope",
    "policy",
    "other_org_caller",
    "other_org_named",
    "platform_admin_home",
    "platform_admin_acted_in",
]


@pytest.mark.parametrize("case", _CASES)
def test_each_org_is_billed_only_for_the_calls_it_was_served(calls: _Calls, case: str) -> None:
    if case in calls.skipped:
        pytest.skip(calls.skipped[case])
    org, want = calls.expected[case]
    assert _metered(org) == want
