"""History policy over the wire: set / list / check / decisions
/ delete against a live Control Plane. Mode-adaptive: the enforcement
assertions run only when the server reports `enforce`; the dry run and the
ledger are exercised in every mode."""

from __future__ import annotations

import time
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit_sync, unique_org

ORG = unique_org("policy")


def _post(client: httpx.Client, op: str, body: dict) -> httpx.Response:
    return client.post(f"/v1/{op}", json=body)


@pytest.fixture
def ns() -> str:
    return f"pol-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def client(control_plane_url: str, mint_test_token):
    # policy.set / policy.delete are ADMIN; under LOOM_AUTH_REQUIRED=false the
    # header is ignored, under =true it is what lets the suite administer rules.
    tok = mint_test_token(org=ORG, namespaces=["*"], roles=["admin"])
    with httpx.Client(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {tok}"},
        timeout=15.0,
    ) as c:
        yield c


def _require_rule(pid: str = "read-before-write") -> dict:
    return {
        "policy_id": pid,
        "effect": "require",
        "actions": ["memory.set"],
        "condition": {
            "op": "formerly",
            "within": "1h",
            "operation": ["memory.get", "memory.search"],
        },
        "description": "a set must follow a read by the same agent within the hour",
    }


def test_set_list_check_delete_round_trip(client: httpx.Client, ns: str) -> None:
    body = {"org": ORG, "namespace": ns, **_require_rule()}
    r = _post(client, "policy.set", body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["rule"]["policy_id"] == "read-before-write" and out["leaf_count"] == 1

    r = _post(client, "policy.list", {"org": ORG, "namespace": ns})
    assert r.status_code == 200, r.text
    listed = r.json()
    assert [x["policy_id"] for x in listed["rules"]] == ["read-before-write"]
    assert listed["mode"] in ("off", "shadow", "enforce")

    # Dry run: a fresh agent has no read in its history → the require denies.
    agent = f"agent-{uuid.uuid4().hex[:6]}"
    r = _post(
        client,
        "policy.check",
        {
            "org": ORG,
            "namespace": ns,
            "operation": "memory.set",
            "agent": agent,
            "args": {"memory_key": "k", "value": "v"},
        },
    )
    assert r.status_code == 200, r.text
    chk = r.json()
    assert chk["decision"] == "deny" and chk["determining_rules"] == ["read-before-write"]
    assert chk["errors"] == [] and chk["write_shaped"] is True
    assert chk["rules"][0]["leaves"][0]["op"] == "formerly"
    assert chk["rules"][0]["leaves"][0]["value"] == 0

    # A read by that agent lands in agent_events; the same dry run then allows.
    r = _post(
        client, "memory.get", {"org": ORG, "namespace": ns, "agent": agent, "memory_key": "k"}
    )
    assert r.status_code in (200, 404), r.text
    r = _post(
        client,
        "policy.check",
        {
            "org": ORG,
            "namespace": ns,
            "operation": "memory.set",
            "agent": agent,
            "args": {"memory_key": "k"},
        },
    )
    assert r.status_code == 200, r.text
    # policy.check drains this replica's event queue first, so the read the
    # line above produced is already history.
    assert r.json()["decision"] == "allow", r.text

    r = _post(
        client, "policy.delete", {"org": ORG, "namespace": ns, "policy_id": "read-before-write"}
    )
    assert r.status_code == 200 and r.json()["removed"] is True
    r = _post(client, "policy.list", {"org": ORG, "namespace": ns})
    assert r.json()["rules"] == []


def test_check_validates_inline_rules_and_rejects_bad_ones(client: httpx.Client, ns: str) -> None:
    r = _post(
        client,
        "policy.check",
        {
            "org": ORG,
            "namespace": ns,
            "operation": "memory.delete",
            "agent": "x",
            "rules": [
                {
                    "policy_id": "cap",
                    "effect": "forbid",
                    "actions": ["memory.*"],
                    "condition": {
                        "op": "count_within",
                        "within": "1h",
                        "operation": "memory.delete",
                        "cmp": "gte",
                        "value": 1,
                    },
                }
            ],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "allow"  # a fresh agent has deleted nothing
    r = _post(
        client,
        "policy.set",
        {
            "org": ORG,
            "namespace": ns,
            "policy_id": "bad",
            "effect": "forbid",
            "actions": ["memory.*"],
            "condition": {"op": "formerly", "within": "9d", "operation": "x"},
        },
    )
    assert r.status_code == 422, r.text
    assert "exceeds policy_max_window_seconds" in r.text


def test_gate_behaviour_matches_the_reported_mode(client: httpx.Client, ns: str) -> None:
    """In `enforce`, a write without the required read is a structured 403 and
    the decision lands in the ledger; in `shadow`, the write succeeds and the
    would-be denial lands in the ledger; in `off`, nothing is recorded."""
    _post(client, "policy.set", {"org": ORG, "namespace": ns, **_require_rule()})
    mode = _post(client, "policy.list", {"org": ORG, "namespace": ns}).json()["mode"]
    agent = f"agent-{uuid.uuid4().hex[:6]}"
    r = _post(
        client,
        "memory.set",
        {"org": ORG, "namespace": ns, "agent": agent, "memory_key": "k", "value": "first write"},
    )
    if mode == "enforce":
        assert r.status_code == 403, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "POLICY_FORBIDDEN"
        assert detail["decision"] == "deny"
        assert detail["determining_rules"] == ["read-before-write"]
        assert detail["errors"] == []
        # a read, then the write goes through
        _post(
            client, "memory.get", {"org": ORG, "namespace": ns, "agent": agent, "memory_key": "k"}
        )
        r2 = _post(
            client,
            "memory.set",
            {"org": ORG, "namespace": ns, "agent": agent, "memory_key": "k", "value": "second"},
        )
        assert r2.status_code == 200, r2.text
    else:
        assert r.status_code == 200, r.text

    dec = _post(client, "policy.decisions", {"org": ORG, "namespace": ns}).json()["rows"]
    if mode == "off":
        assert dec == []
    else:
        denied = [d for d in dec if d["decision"] == "deny" and d["agent"] == agent]
        assert denied, dec
        assert denied[0]["mode"] == mode
        assert denied[0]["enforced"] is (mode == "enforce")
        assert denied[0]["operation"] == "memory.set"
    _post(client, "policy.delete", {"org": ORG, "namespace": ns, "policy_id": "read-before-write"})


def _decisions_of(client: httpx.Client, ns: str, operation: str) -> list[dict]:
    """The decisions the namespace's ledger lists for `operation`. A decision row is
    written after its call is answered, so the read waits for one, up to a deadline."""
    until = time.monotonic() + 20.0
    while True:
        r = _post(client, "policy.decisions", {"org": ORG, "namespace": ns})
        rows = r.json()["rows"] if r.status_code == 200 else []
        found = [d for d in rows if d["operation"] == operation]
        if found or time.monotonic() >= until:
            return found
        time.sleep(0.5)


def test_an_update_by_id_is_judged_by_the_rules_of_the_rows_namespace(
    client: httpx.Client, ns: str
) -> None:
    """`memory.update_by_id` names a row's id and no namespace: the rules of the namespace
    that holds the row judge it. In `enforce`, a rule that denies it answers a structured
    403, the row keeps its version and the decision lands in that namespace's ledger
    under the op's name; in `shadow`, the update is served and the would-be denial lands
    there; in `off`, nothing is recorded."""
    rule = {
        "policy_id": "no-update-by-id",
        "effect": "forbid",
        "actions": ["memory.update_by_id"],
        # A count is never below zero: the rule denies every call it applies to.
        "condition": {
            "op": "count_within",
            "within": "1h",
            "operation": ["memory.update_by_id"],
            "cmp": "gte",
            "value": 0,
        },
    }
    # The rule is stored before the namespace's first call, so every replica reads it.
    r = _post(client, "policy.set", {"org": ORG, "namespace": ns, **rule})
    assert r.status_code == 200, r.text
    mode = _post(client, "policy.list", {"org": ORG, "namespace": ns}).json()["mode"]
    r = _post(
        client,
        "memory.set",
        {"org": ORG, "namespace": ns, "agent": "a", "memory_key": "k", "value": "as written"},
    )
    assert r.status_code == 200, r.text
    memory_id, written = r.json()["memory_id"], r.json()["version"]

    r = _post(client, "memory.update_by_id", {"org": ORG, "memory_id": memory_id, "value": "new"})
    head = _post(client, "memory.get_by_id", {"org": ORG, "memory_id": memory_id}).json()
    assert head["found"] is True, head
    if mode == "enforce":
        assert r.status_code == 403, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "POLICY_FORBIDDEN"
        assert detail["decision"] == "deny"
        assert detail["determining_rules"] == ["no-update-by-id"]
        assert detail["errors"] == []
        assert (head["version"], head["value"]) == (written, "as written")
    else:
        assert r.status_code == 200 and r.json()["updated"] is True, r.text
        assert head["version"] > written and head["value"] == "new"

    if mode == "off":
        dec = _post(client, "policy.decisions", {"org": ORG, "namespace": ns}).json()["rows"]
        assert dec == []
    else:
        (denied,) = _decisions_of(client, ns, "memory.update_by_id")
        assert (denied["decision"], denied["mode"]) == ("deny", mode)
        assert denied["enforced"] is (mode == "enforce")
        assert denied["determining_rules"] == ["no-update-by-id"]
    _post(client, "policy.delete", {"org": ORG, "namespace": ns, "policy_id": "no-update-by-id"})


def _denials_of(
    client: httpx.Client, ns: str, operation: str, agent: str, *, wait_s: float = 20.0
) -> list[dict]:
    """The `deny` rows the namespace's ledger lists for `operation` under `agent`. A
    decision row is written after its call is answered, so the read waits for one, up to
    `wait_s`."""
    until = time.monotonic() + wait_s
    while True:
        r = _post(client, "policy.decisions", {"org": ORG, "namespace": ns, "decision": "deny"})
        rows = r.json()["rows"] if r.status_code == 200 else []
        found = [d for d in rows if (d["operation"], d["agent"]) == (operation, agent)]
        if found or time.monotonic() >= until:
            return found
        time.sleep(0.5)


def test_a_cap_by_agent_counts_the_calls_of_an_op_whose_input_takes_no_agent(
    client: httpx.Client, ns: str
) -> None:
    """`blacklist.list` takes no `agent`: a call that sends one is recorded under it, and
    a rule keyed by agent reads the calls recorded under the agent the call sends. In
    `enforce`, a cap of two calls an hour refuses a later call of that agent with a
    structured 403 that names the rule, and the namespace's decisions for the op carry
    that agent; in `shadow`, every call is served and the would-be denial lands there
    under that agent; in `off`, nothing is recorded."""
    rule = {
        "policy_id": "list-cap",
        "effect": "forbid",
        "actions": ["blacklist.list"],
        "condition": {
            "op": "count_within",
            "within": "1h",
            "operation": ["blacklist.list"],
            "cmp": "gte",
            "value": 2,
        },
    }
    # The rule is stored before the namespace's first call, so every replica reads it.
    r = _post(client, "policy.set", {"org": ORG, "namespace": ns, **rule})
    assert r.status_code == 200, r.text
    mode = _post(client, "policy.list", {"org": ORG, "namespace": ns}).json()["mode"]
    agent = f"bot-{uuid.uuid4().hex[:6]}"
    body = {"org": ORG, "namespace": ns, "agent": agent}

    def listed() -> httpx.Response:
        return past_rate_limit_sync(lambda: _post(client, "blacklist.list", body))

    if mode == "off":
        assert [listed().status_code for _ in range(3)] == [200, 200, 200]
        dec = _post(client, "policy.decisions", {"org": ORG, "namespace": ns}).json()["rows"]
        assert dec == []
    else:
        # An earlier call's row may still sit in another worker's emitter queue, so the
        # cap is reached within a deadline, not at a fixed call.
        until = time.monotonic() + 20.0
        refused: httpx.Response | None = None
        recorded: list[dict] = []
        while refused is None and not recorded and time.monotonic() < until:
            r = listed()
            if r.status_code == 403:
                refused = r
                continue
            assert r.status_code == 200, r.text
            if mode == "shadow":
                recorded = _denials_of(client, ns, "blacklist.list", agent, wait_s=0)
            time.sleep(0.2)
        assert (refused is not None) is (mode == "enforce"), "a call of the agent over its cap"
        if refused is not None:
            detail = refused.json()["detail"]
            assert detail["code"] == "POLICY_FORBIDDEN"
            assert detail["decision"] == "deny"
            assert detail["determining_rules"] == ["list-cap"]
            assert detail["errors"] == []
        denied = _denials_of(client, ns, "blacklist.list", agent)
        assert denied, _decisions_of(client, ns, "blacklist.list")
        assert (denied[0]["mode"], denied[0]["enforced"]) == (mode, mode == "enforce")
        assert denied[0]["determining_rules"] == ["list-cap"]
        every = _decisions_of(client, ns, "blacklist.list")
        assert {d["agent"] for d in every} == {agent}, every
    _post(client, "policy.delete", {"org": ORG, "namespace": ns, "policy_id": "list-cap"})


_UNKNOWN = ["protected history unavailable"]


def _decided_with(
    client: httpx.Client, ns: str, operation: str, agent: str, errors: list[str]
) -> list[dict]:
    """The decisions the namespace's ledger lists for `operation` under `agent` that carry
    exactly `errors`. A decision row is written after its call is answered, so the read
    waits for one, up to a deadline."""
    until = time.monotonic() + 20.0
    while True:
        r = _post(client, "policy.decisions", {"org": ORG, "namespace": ns})
        rows = r.json()["rows"] if r.status_code == 200 else []
        found = [
            d
            for d in rows
            if (d["operation"], d["agent"], d["errors"]) == (operation, agent, errors)
        ]
        if found or time.monotonic() >= until:
            return found
        time.sleep(0.5)


def test_a_marked_call_makes_a_breadth_leaf_keyed_by_agent_unknown_for_the_agent_it_is_recorded_under(
    client: httpx.Client, ns: str, ch_client: Any
) -> None:
    """`blacklist.list` takes no `agent`: a call that sends one is recorded under it. A
    `breadth_within` leaf keyed by agent is unknown while a marked call sits in its window
    under the agent the judged call is recorded under. In `enforce`, the call of that
    agent after the marked one answers a structured 403 with the reason and no rule, and
    the namespace's ledger holds a `deny` row of that agent with the reason; in `shadow`,
    the call is served and an `allow` row carries the reason; in `off`, nothing is
    recorded. A call that sends another agent is served in every mode."""
    rule = {
        "policy_id": "breadth-by-agent",
        "effect": "forbid",
        "actions": ["blacklist.list"],
        # The count is never over a million: the rule refuses only where its leaf is unknown.
        "condition": {
            "op": "breadth_within",
            "within": "1h",
            "key": "agent",
            "cmp": "gt",
            "value": 1_000_000,
        },
    }
    # The rule is stored before the namespace's first call, so every replica reads it.
    r = _post(client, "policy.set", {"org": ORG, "namespace": ns, **rule})
    assert r.status_code == 200, r.text
    mode = _post(client, "policy.list", {"org": ORG, "namespace": ns}).json()["mode"]
    agent, other = (f"bot-{uuid.uuid4().hex[:6]}" for _ in range(2))

    def listed(sent: str) -> httpx.Response:
        body = {"org": ORG, "namespace": ns, "agent": sent}
        return past_rate_limit_sync(lambda: _post(client, "blacklist.list", body))

    first = listed(agent)
    assert first.status_code == 200, first.text
    ch_client.insert(
        "loom.agent_events_private",
        [[ORG, ns, agent, "-", "-", "blacklist.list", uuid.uuid4().hex, 1, True, "request", 1]],
        column_names=[
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "operation",
            "request_id",
            "latency_ms",
            "success",
            "kind",
            "mirror_marked",
        ],
    )
    second = listed(agent)
    if mode == "enforce":
        assert second.status_code == 403, second.text
        detail = second.json()["detail"]
        assert detail["code"] == "POLICY_FORBIDDEN"
        assert detail["message"] == "blacklist.list denied: protected history unavailable"
        assert detail["decision"] == "deny"
        assert detail["determining_rules"] == detail["enforcing_rules"] == []
        assert detail["errors"] == _UNKNOWN
        (judged,) = detail["rules"]
        assert (judged["policy_id"], judged["holds"]) == ("breadth-by-agent", None)
        (leaf,) = judged["leaves"]
        assert (leaf["error"], leaf["value"]) == (_UNKNOWN[0], None)
    else:
        assert second.status_code == 200, second.text
    served = listed(other)
    assert served.status_code == 200, served.text

    if mode == "off":
        dec = _post(client, "policy.decisions", {"org": ORG, "namespace": ns}).json()["rows"]
        assert dec == []
    else:
        (unknown,) = _decided_with(client, ns, "blacklist.list", agent, _UNKNOWN)
        assert unknown["decision"] == ("deny" if mode == "enforce" else "allow")
        assert (unknown["mode"], unknown["enforced"]) == (mode, mode == "enforce")
        assert unknown["determining_rules"] == []
        (known,) = _decided_with(client, ns, "blacklist.list", other, [])
        assert (known["decision"], known["enforced"]) == ("allow", False)
    _post(client, "policy.delete", {"org": ORG, "namespace": ns, "policy_id": "breadth-by-agent"})


_MCP_PROTOCOL = "2025-06-18"


def _mcp_session(client: httpx.Client, client_name: str) -> dict[str, str]:
    """The header of an MCP session opened under `client_name`. The id the server assigns
    names the connection's agent, so every server process reads it."""
    hello = {
        "protocolVersion": _MCP_PROTOCOL,
        "capabilities": {},
        "clientInfo": {"name": client_name},
    }
    call = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": hello}
    r = client.post("/mcp", json=call)
    assert r.status_code == 200 and "result" in r.json(), r.text
    return {"Mcp-Session-Id": r.headers["Mcp-Session-Id"]}


def _mcp_call(
    client: httpx.Client, session: dict[str, str], op: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """The result of `op` called through `loom_op` in the session."""
    params = {"name": "loom_op", "arguments": {"op": op, "arguments": arguments}}
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": params}
    r = past_rate_limit_sync(lambda: client.post("/mcp", json=call, headers=session))
    assert r.status_code == 200 and "error" not in r.json(), r.text
    return dict(r.json()["result"])


def _traced_agents(ch_client: Any, ns: str, operations: list[str]) -> dict[str, set[str]]:
    """The agents the trace holds the MCP calls of each of `operations` under, in the
    namespace. A trace row is written after its call is answered, so the read waits for
    a row of every operation, up to a deadline."""
    until = time.monotonic() + 20.0
    while True:
        rows = ch_client.query(
            "SELECT operation, agent FROM loom.agent_events "
            "WHERE org = {org:String} AND namespace = {ns:String} AND transport = 'mcp' "
            "AND operation IN {ops:Array(String)} GROUP BY operation, agent",
            parameters={"org": ORG, "ns": ns, "ops": operations},
        ).result_rows
        found: dict[str, set[str]] = {}
        for operation, agent in rows:
            found.setdefault(operation, set()).add(agent)
        if set(found) == set(operations) or time.monotonic() >= until:
            return found
        time.sleep(0.5)


def test_an_mcp_call_that_names_no_agent_is_recorded_and_judged_under_its_connections_agent(
    client: httpx.Client, ns: str, ch_client: Any
) -> None:
    """Over an MCP session with a client name, a call that names no agent is recorded
    under the connection's agent whatever the op: `memory.get`, whose input takes an agent,
    `memory.list`, which reads across agents, and `knowledge.search`, whose input takes
    none, each leave their trace row under it. A `breadth_within` leaf keyed by agent is
    then unknown for `memory.list` while a marked call sits in its window under that
    agent: in `enforce` the call answers `POLICY_FORBIDDEN` with the reason and no rule,
    and the namespace's ledger holds a `deny` row of that agent; in `shadow` it is served
    and an `allow` row of that agent carries the reason; in `off` nothing is recorded."""
    rule = {
        "policy_id": "breadth-by-agent-over-mcp",
        "effect": "forbid",
        "actions": ["memory.list"],
        # The count is never over a million: the rule refuses only where its leaf is unknown.
        "condition": {
            "op": "breadth_within",
            "within": "1h",
            "key": "agent",
            "cmp": "gt",
            "value": 1_000_000,
        },
    }
    # The rule is stored before the namespace's first call, so every replica reads it.
    r = _post(client, "policy.set", {"org": ORG, "namespace": ns, **rule})
    assert r.status_code == 200, r.text
    mode = _post(client, "policy.list", {"org": ORG, "namespace": ns}).json()["mode"]
    agent = f"bot-{uuid.uuid4().hex[:6]}"
    session = _mcp_session(client, agent)
    calls = {
        "memory.get": {"namespace": ns, "memory_key": "k"},
        "memory.list": {"namespace": ns},
        "knowledge.search": {"namespace": ns, "query": "q", "search_mode": "lexical"},
    }
    for op, arguments in calls.items():
        result = _mcp_call(client, session, op, arguments)
        assert result.get("isError") is not True, (op, result)
    assert _traced_agents(ch_client, ns, sorted(calls)) == dict.fromkeys(calls, {agent})

    ch_client.insert(
        "loom.agent_events_private",
        [[ORG, ns, agent, "-", "-", "knowledge.search", uuid.uuid4().hex, 1, True, "request", 1]],
        column_names=[
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "operation",
            "request_id",
            "latency_ms",
            "success",
            "kind",
            "mirror_marked",
        ],
    )
    judged = _mcp_call(client, session, "memory.list", {"namespace": ns})
    if mode == "enforce":
        assert judged["isError"] is True, judged
        detail = judged["structuredContent"]
        assert detail["code"] == "POLICY_FORBIDDEN"
        assert detail["message"] == "memory.list denied: protected history unavailable"
        assert detail["decision"] == "deny"
        assert detail["determining_rules"] == detail["enforcing_rules"] == []
        assert detail["errors"] == _UNKNOWN
    else:
        assert judged.get("isError") is not True, judged

    if mode == "off":
        dec = _post(client, "policy.decisions", {"org": ORG, "namespace": ns}).json()["rows"]
        assert dec == []
    else:
        (unknown,) = _decided_with(client, ns, "memory.list", agent, _UNKNOWN)
        assert unknown["decision"] == ("deny" if mode == "enforce" else "allow")
        assert (unknown["mode"], unknown["enforced"]) == (mode, mode == "enforce")
        assert unknown["determining_rules"] == []
        # The call before the marked one was judged under the same agent, with its count.
        (known,) = _decided_with(client, ns, "memory.list", agent, [])
        assert (known["decision"], known["enforced"]) == ("allow", False)
    _post(
        client,
        "policy.delete",
        {"org": ORG, "namespace": ns, "policy_id": "breadth-by-agent-over-mcp"},
    )
