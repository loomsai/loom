"""`loom_op` reaches an op the roster leaves unlisted.

Claude Code's MCP client calls only tools it was listed, so ops a listing names
with "(via loom_op)" (tracker.flaky, task.pull, …) need a listed way in.
`loom_op {op, arguments}` is rewritten
into the target's own `tools/call` before authorization, so it runs the same
path a listed tool runs."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import server.transport.mcp as mcp
import server.transport.mcp_call as mcp_call
from server.auth.jwt import mint_token
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.settings import settings
from server.transport import mcp_op
from server.transport.mcp_tools import _tools_descriptor


def _call(op: str, arguments: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    args: dict[str, Any] = {"op": op, **extra}
    if arguments is not None:
        args["arguments"] = arguments
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": args},
    }


def _client(monkeypatch: pytest.MonkeyPatch, *, authed: bool) -> TestClient:
    if authed:
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(settings, "identity_provider", "")
        monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    else:
        monkeypatch.setattr(settings, "identity_provider", "single-user")
    app = FastAPI()
    mcp.attach(app)
    return TestClient(app)


@pytest.mark.parametrize("toolset", ["core", "coding", "tracker", "tasks", "atomic", "readonly"])
def test_every_roster_lists_loom_op(toolset: str) -> None:
    names = {t["name"] for t in asyncio.run(_tools_descriptor(toolset=toolset))}
    assert "loom_op" in names, toolset


def test_help_lists_matching_ops_name_matches_first_and_never_a_hidden_one() -> None:
    cat = mcp_op.catalog("task")
    assert cat["ops"][0]["op"].startswith("task.")
    assert mcp_op.catalog("tracker flaky")["ops"][0]["op"] == "tracker.flaky"
    # several ops in one ask: any word matches, best-covered names first
    first = [r["op"] for r in mcp_op.catalog("tracker similar flaky test_signal")["ops"][:3]]
    assert set(first) == {"tracker.similar", "tracker.flaky", "tracker.test_signal"}
    listed = {r["op"] for r in mcp_op.catalog("", limit=1000)["ops"]}
    assert listed and not (listed & _MCP_HIDDEN_OPS)
    flaky = next(r for r in mcp_op.catalog("tracker.flaky")["ops"])
    assert flaky["required"] == ["namespace", "test_name"] and flaky["purpose"]


def test_loom_op_runs_the_target_through_the_listed_tool_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []
    tool = "loom_tracker_flaky"
    op = mcp_call.TOOLS_BY_NAME[tool]

    async def _handler(inp: Any) -> Any:
        seen.append(inp)
        return op.output_model(test_name=inp.test_name, verdict="no_flaky_signal")

    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, tool, dataclasses.replace(op, handler=_handler))

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": "o", "namespace": "n", "agent": "claude-code"}

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    r = _client(monkeypatch, authed=False).post(
        "/mcp",
        json=_call("tracker.flaky", {"test_name": "02346_text_index", "namespace": "tracker-n"}),
    )
    body = r.json()["result"]
    assert not body.get("isError"), body
    assert body["structuredContent"]["verdict"] == "no_flaky_signal"
    # the target runs on the arguments the call gave, as a listed call does
    assert seen and seen[0].test_name == "02346_text_index" and seen[0].namespace == "tracker-n"


def test_a_handler_over_mcp_names_mentor_ops_for_the_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler run over MCP sees the call's `hint_namer`, as context.pack and
    mentor.brief do; `test_name` only carries the rendered text back out."""
    from server.insights.app import mentor

    tool = "loom_tracker_flaky"
    op = mcp_call.TOOLS_BY_NAME[tool]

    async def _handler(inp: Any) -> Any:
        return op.output_model(
            test_name=mentor.named_for_caller("search.query"), verdict="no_flaky_signal"
        )

    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, tool, dataclasses.replace(op, handler=_handler))

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": "o", "namespace": "n", "agent": "claude-code"}

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    r = _client(monkeypatch, authed=False).post(
        "/mcp",
        json=_call("tracker.flaky", {"test_name": "02346_text_index", "namespace": "tracker-n"}),
    )
    assert r.json()["result"]["structuredContent"]["test_name"] == "loom_search"


def test_a_handler_failure_names_the_op_routed_through_loom_op(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.transport import mcp_outcome

    op = OPERATIONS_BY_NAME["tracker.flaky"]

    async def _handler(inp: Any) -> Any:
        raise RuntimeError("database exception detail")

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": "o", "namespace": "n", "agent": "claude-code"}

    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, dataclasses.replace(op, handler=_handler)
    )
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", lambda *a, **k: None)
    response = _client(monkeypatch, authed=False).post(
        "/mcp", json=_call(op.name, {"test_name": "probe", "namespace": "tracker-n"})
    )
    assert response.status_code == 200
    error = response.json()["error"]
    data = error["data"]
    assert (data["code"], data["op"], data["retryable"]) == ("INTERNAL_ERROR", op.name, False)
    assert op.name in error["message"] and data["request_id"] in error["message"]
    assert "database exception detail" not in response.text


def test_a_hidden_op_is_refused_as_a_direct_call_is(monkeypatch: pytest.MonkeyPatch) -> None:
    hidden = sorted(_MCP_HIDDEN_OPS)[0]
    body = _client(monkeypatch, authed=False).post("/mcp", json=_call(hidden)).json()["result"]
    # still refused, with why and what to call instead
    assert body["isError"] and body["structuredContent"]["code"] == "OP_NOT_ON_MCP"
    direct = {
        "jsonrpc": "2.0",
        "id": 8,
        "method": "tools/call",
        "params": {"name": f"loom_{hidden.replace('.', '_')}", "arguments": {}},
    }
    body = _client(monkeypatch, authed=False).post("/mcp", json=direct).json()["result"]
    assert (
        body["isError"] and "is not callable on this MCP connection" in body["content"][0]["text"]
    )


def test_knowledge_search_is_called_by_name_on_every_listing_and_listed_on_all_and_readonly() -> (
    None
):
    """`loom_search` passes a document search its query, `top_k`, `tags`,
    `namespace_scope`, `since`, `until` and `include_turns`; the folder, format, block type
    and every-tag filters, and the date window a `coding` listing does not show, are
    reached by calling the op by name, on every listing that carries `loom_op`. Fails
    when `loom_op` refuses the op or changes its arguments, when a curated listing
    carries its tool or `all`, `readonly` or `assistant` lacks it, or when the help row
    leaves a filter out."""
    from server.operations.toolsets import op_toolsets

    arguments = {
        "query": "retention policy",
        "since": "2024-03-01T00:00:00Z",
        "uri_prefix": ["guides/"],
        "formats": ["md"],
        "tags": ["a", "b"],
        "tags_every": True,
    }
    for toolset in (None, "coding", "readonly"):
        rewritten, early = mcp_op.route(
            _call("knowledge.search", dict(arguments)), toolset=toolset, auth=None
        )
        assert early is None, (toolset, early)
        assert rewritten["params"] == {"name": "loom_knowledge_search", "arguments": arguments}
    assert mcp_op.hidden_refusal("knowledge.search", None) is None
    refused = mcp_op.hidden_refusal("memory.search", None)
    assert refused is not None and refused["code"] == "OP_NOT_ON_MCP"
    assert op_toolsets("knowledge.search") == ["all", "assistant"]

    def names(toolset: str) -> set[str]:
        return {t["name"] for t in asyncio.run(_tools_descriptor(toolset=toolset))}

    for toolset in ("all", "readonly", "assistant"):
        assert "loom_knowledge_search" in names(toolset), toolset
    for toolset in ("core", "coding", "atomic", "tasks", "tracker"):
        assert "loom_knowledge_search" not in names(toolset), toolset
    row = next(
        r for r in mcp_op.catalog("knowledge.search")["ops"] if r["op"] == "knowledge.search"
    )
    assert {"since", "until", "uri_prefix", "formats", "block_types", "tags_every"} <= set(
        row["optional"]
    )
    assert "known_as_of" in row["optional"]


def test_an_agent_settles_a_conflict_over_mcp_and_the_queues_own_views_stay_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With auth on, the agent that owns the namespace runs conflicts.resolve through
    loom_op with its writer's token, and is refused once its owner grant is lowered.
    The Review queue's suggestions and allowlist stay off MCP."""
    import time

    from server.core import grant_cache
    from server.operations.base import grant_rank

    held = {"fleet-a": "admin"}

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        mine = held if subject == "sa:fleet:a" else {}
        return grant_cache.GrantMap(ranks={ns: grant_rank(role) for ns, role in mine.items()})

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    seen: list[Any] = []
    tool = "loom_conflicts_resolve"
    op = mcp_call.TOOLS_BY_NAME[tool]

    async def _handler(inp: Any) -> Any:
        seen.append(inp)
        return op.output_model(
            resolved=True, decision=inp.decision, affected_memory_ids=[inp.memory_id]
        )

    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, tool, dataclasses.replace(op, handler=_handler))

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": "acme", "namespace": "fleet-a", "agent": "a"}

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    now = int(time.time())
    tok = mint_token(  # as a workload trust's exchange mints it for agent `a`
        subject="sa:fleet:a",
        org="acme",
        namespaces=["fleet-a"],
        roles=[],
        ns_roles={"fleet-a": "writer"},
        ttl_seconds=300,
        is_service_account=True,
        parent_subjects=["sa:fleet"],
        parent_iats=[now],
        issued_at=now,
    )
    client = _client(monkeypatch, authed=True)

    def post(op_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        r = client.post(
            "/mcp", json=_call(op_name, arguments), headers={"Authorization": f"Bearer {tok}"}
        )
        return r.json()["result"]

    settle = {"memory_id": "m1", "decision": "revise"}
    body = post("conflicts.resolve", settle)
    assert not body.get("isError"), body
    assert body["structuredContent"]["affected_memory_ids"] == ["m1"]
    assert [(i.namespace, i.decision) for i in seen] == [("fleet-a", "revise")]
    # Another admin op stays an admin's, and so does this one without the owner grant.
    assert post("memory.reindex")["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    held["fleet-a"] = "writer"
    assert post("conflicts.resolve", settle)["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert len(seen) == 1

    by_name = {r["op"] for r in mcp_op.catalog("conflicts", limit=1000)["ops"]}
    assert {"conflicts.list", "conflicts.resolve"} <= by_name
    listed = {t["name"] for t in asyncio.run(_tools_descriptor(toolset="all"))}
    assert {"loom_conflicts_list", "loom_conflicts_resolve"} <= listed
    for hidden in ("conflicts.propose_revision", "conflicts.allowlist_remove"):
        refused = post(hidden)
        assert refused["isError"] and refused["structuredContent"]["code"] == "OP_NOT_ON_MCP"


def test_an_unknown_op_names_the_nearest_ones() -> None:
    _, early = mcp_op.route(_call("tracker.flakey"), toolset="coding", auth=None)
    assert early is not None
    sc = early["result"]["structuredContent"]
    assert sc["code"] == "UNKNOWN_OP" and "tracker.flaky" in sc["did_you_mean"]


@pytest.mark.parametrize(
    "extra",
    [
        {"args": {"namespace": "team"}},  # the arguments under another name
        {"namespace": "team"},  # an argument beside them
        {"query": "deploy"},  # help's key beside an op
        {"_idempotency_key": "k1"},  # one only the inner arguments carry
    ],
)
def test_a_key_beside_op_and_arguments_is_refused_and_nothing_runs(
    extra: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dropped, the op would run on its defaults: a memory.list of the caller's own
    # namespace, answered as if it were the one the call named.
    ledgered: list[tuple[str, str]] = []
    monkeypatch.setattr(
        mcp_op,
        "emit_token_refusal",
        lambda name, auth, error_code: ledgered.append((name, error_code)),
    )
    rewritten, early = mcp_op.route(_call("memory.list", None, **extra), toolset=None, auth=None)
    assert early is not None and rewritten["params"]["name"] == "loom_op"
    result = early["result"]
    sc = result["structuredContent"]
    assert result["isError"] and sc["code"] == "UNKNOWN_ARGUMENT"
    assert sc["ignored_args"] == sorted(extra) and '"op": "memory.list"' in sc["hint"]
    assert sc["op"] == "memory.list" and "prefix" in sc["optional"]
    assert ledgered == [("memory.list", "UNKNOWN_ARGUMENT")]
    # The same arguments nested under "arguments" route to the op.
    inner = extra.get("args", extra)
    rewritten, early = mcp_op.route(_call("memory.list", inner), toolset=None, auth=None)
    assert early is None and rewritten["params"]["arguments"] == inner


@pytest.mark.parametrize(
    ("arguments", "extra", "stray"),
    [({"query": "memory"}, {}, ["arguments"]), (None, {"querry": "memory"}, ["querry"])],
)
def test_help_with_a_key_beside_op_and_query_is_refused(
    arguments: dict[str, Any] | None, extra: dict[str, Any], stray: list[str]
) -> None:
    # Dropped, help would answer the whole catalog for a query it never read.
    _, early = mcp_op.route(_call("help", arguments, **extra), toolset=None, auth=None)
    assert early is not None
    sc = early["result"]["structuredContent"]
    assert sc["code"] == "UNKNOWN_ARGUMENT" and sc["ignored_args"] == stray
    assert '"query"' in sc["hint"]


def test_help_with_a_query_past_the_bound_of_a_listed_name_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Answered with the whole catalog, help would answer for a query it never read.
    named: list[str] = []
    monkeypatch.setattr(mcp_op.invocation, "name_call", named.append)
    _, early = mcp_op.route(_call("help", query="memory " * 300), toolset=None, auth=None)
    assert early is not None and early["result"]["isError"] is True
    sc = early["result"]["structuredContent"]
    assert (sc["code"], sc["error"]) == ("VALIDATION_FAILED", mcp_op.HELP_QUERY_ERROR)
    assert '"query"' in sc["hint"] and "ops" not in sc and sc["retryable"] is False
    assert named == []  # a refused query is no catalog read (`loom_op.help`)


def test_the_other_kinds_key_sent_empty_is_no_stray_key() -> None:
    # A client that sends every listed property sends the other kind's key empty.
    for empty in (None, "", {}):
        rewritten, early = mcp_op.route(
            _call("memory.list", {"prefix": "a"}, query=empty), toolset=None, auth=None
        )
        assert early is None and rewritten["params"]["arguments"] == {"prefix": "a"}
        req = _call("help", query="memory")
        req["params"]["arguments"]["arguments"] = empty
        _, early = mcp_op.route(req, toolset=None, auth=None)
        assert early is not None and early["result"]["isError"] is False


@pytest.mark.parametrize("raw", ['{"namespace": "team"}', 4, ["team"]])
def test_a_non_object_arguments_is_refused_and_nothing_runs(
    raw: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dropped, the op would run on its defaults: a model that sends the object as a JSON
    # string would read the caller's own namespace as the one it named. The model wrote
    # the value, so the refusal is a tool result it reads, not a JSON-RPC error frame.
    ledgered: list[tuple[str, str]] = []
    monkeypatch.setattr(
        mcp_op,
        "emit_token_refusal",
        lambda name, auth, error_code: ledgered.append((name, error_code)),
    )
    req = _call("memory.list")
    req["params"]["arguments"]["arguments"] = raw
    _, early = mcp_op.route(req, toolset=None, auth=None)
    assert early is not None and early["result"]["isError"]
    sc = early["result"]["structuredContent"]
    assert sc["code"] == "VALIDATION_FAILED" and '"arguments": {' in sc["hint"]
    assert sc["op"] == "memory.list" and "prefix" in sc["optional"]
    assert ledgered == [("memory.list", "VALIDATION_FAILED")]


@pytest.mark.parametrize("raw", [None, "", {}, [], 0, False])
def test_an_empty_arguments_is_no_arguments(raw: Any) -> None:
    # As for a listed tool: an empty value carries no argument to drop.
    req = _call("memory.list")
    req["params"]["arguments"]["arguments"] = raw
    rewritten, early = mcp_op.route(req, toolset=None, auth=None)
    assert early is None and rewritten["params"]["arguments"] == {}


@pytest.mark.parametrize("key", ["x" * 2048, "\ud800"])
def test_a_stray_key_too_large_or_invalid_to_echo_is_refused_unnamed(key: str) -> None:
    # Named, a long key would ride the refusal four times and a lone surrogate would fail
    # the response's UTF-8 encoding: the refusal names neither, as a private op's does.
    _, early = mcp_op.route(_call("memory.list", {}, **{key: True}), toolset=None, auth=None)
    assert early is not None
    result = early["result"]
    assert result["structuredContent"]["code"] == "UNKNOWN_ARGUMENT"
    assert "ignored_args" not in result["structuredContent"]
    encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
    assert len(encoded) < 1500


def test_a_readonly_connection_routes_reads_only() -> None:
    _, early = mcp_op.route(_call("task.create", {"title": "x"}), toolset="readonly", auth=None)
    assert early is not None and "read-only" in early["result"]["structuredContent"]["error"]
    rewritten, early = mcp_op.route(
        _call("tracker.flaky", {"test_name": "t"}), toolset="readonly", auth=None
    )
    assert early is None and rewritten["params"]["name"] == "loom_tracker_flaky"


def test_a_readonly_connection_routes_the_report_queue() -> None:
    """`knowledge.reports.list` changes nothing and is called at the viewer floor. Fails
    when it is declared a write: a `readonly` connection then refuses it and leaves it
    out of help, a client is told the tool changes state, and a filter misspelt close
    to a real one is refused with "Nothing was written"."""
    from server.transport import arg_check
    from server.transport.mcp_tools import _tool_annotations

    name = "knowledge.reports.list"
    op = OPERATIONS_BY_NAME[name]
    rewritten, early = mcp_op.route(_call(name, {}), toolset="readonly", auth=None)
    assert early is None, early
    assert rewritten["params"]["name"] == "loom_knowledge_reports_list"
    assert name in {r["op"] for r in mcp_op.catalog(name, toolset="readonly")["ops"]}
    assert _tool_annotations(op) == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
    }
    # As for every read: the call is served without the filter, and the answer names it.
    args = {"org": "o", "namespace": "n", "state": ["open"]}
    assert arg_check.named_argument_error(op, args) is None
    assert arg_check.ignored_block(op, args) == {
        "ignored_args": ["state"],
        "did_you_mean": {"state": "states"},
    }


def test_help_names_the_arguments_the_listing_leaves_out() -> None:
    """A field marked `MCP_HIDDEN` is in no listed schema, so the help row is where an
    agent learns of one a guide tells it to pass. Fails when a row of `HELP_ONLY_ARGS`
    names an op `loom_op` does not route or an argument its model lacks, requires or
    lists; when a help row, the envelope refusal or the unknown-op refusal leaves a
    named argument out; and when a row names a hidden field the table does not."""
    from server.operations.base import MCP_HIDDEN
    from server.transport import arg_feedback
    from server.transport.mcp_descriptions import HELP_ONLY_ARGS

    def row(name: str) -> dict[str, Any]:
        return next(r for r in mcp_op.catalog(name, limit=1000)["ops"] if r["op"] == name)

    assert HELP_ONLY_ARGS
    for name, hidden in HELP_ONLY_ARGS.items():
        op = OPERATIONS_BY_NAME[name]
        assert not mcp_op.is_hidden(name), name
        fields = op.input_model.model_fields
        for arg in hidden:
            assert arg in fields and not fields[arg].is_required(), (name, arg)
            assert fields[arg].json_schema_extra == MCP_HIDDEN, (name, arg)
        assert not set(hidden) & set(arg_feedback.optional_args(op)), name
        assert row(name)["optional"][-len(hidden) :] == list(hidden), name
    assert {"since", "until", "cursor"} <= set(row("memory.history")["optional"])
    ask = row("memory.ask")["optional"]
    # A hidden field the table does not name stays out of the row.
    assert "known_as_of" in ask and "stated_dates_only" not in ask
    assert "revision" in row("knowledge.get")["optional"]
    # The two other rows built the same way: a key beside `op` and `arguments`, and a
    # name no op answers to.
    _, early = mcp_op.route(_call("memory.list", {}, stray=True), toolset=None, auth=None)
    assert early is not None
    assert {"known_as_of", "cursor"} <= set(early["result"]["structuredContent"]["optional"])
    _, early = mcp_op.route(_call("memory.histori", {}), toolset=None, auth=None)
    assert early is not None
    near = {r["op"]: r for r in early["result"]["structuredContent"]["ops"]}
    assert "since" in near["memory.history"]["optional"]


def test_a_readonly_refusal_suggests_only_reads() -> None:
    by_name = {op.name: op for op in ALL_OPERATIONS}
    for name in ("task.create", "task.creat"):
        _, early = mcp_op.route(_call(name, {}), toolset="readonly", auth=None)
        assert early is not None
        near = early["result"]["structuredContent"]["did_you_mean"]
        assert near and all(by_name[n].read_only for n in near), near


def test_the_namespace_check_sees_the_inner_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dispatch-level namespace gate reads the TARGET's arguments: a
    namespace the token cannot reach is refused before any handler runs."""
    from server.auth import authz

    async def _no_grant(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    tok = mint_token(
        subject="lo-agent@dev",
        org="dev",
        namespaces=["alpha"],
        roles=["writer"],
        ttl_seconds=300,
        is_service_account=True,
    )
    r = _client(monkeypatch, authed=True).post(
        "/mcp",
        json=_call("tracker.flaky", {"test_name": "t", "namespace": "beta"}),
        headers={"Authorization": f"Bearer {tok}"},
    )
    sc = r.json()["result"]["structuredContent"]
    # "beta" names no namespace at all — said so, never the claim text
    assert sc["code"] == "UNKNOWN_NAMESPACE" and sc["namespace"] == "beta"
    from server.transport import namespace_resolve as nr

    monkeypatch.setattr(nr, "known_namespaces", lambda org: {"beta": "acme/beta"})
    r = _client(monkeypatch, authed=True).post(
        "/mcp",
        json=_call("tracker.flaky", {"test_name": "t", "namespace": "beta"}),
        headers={"Authorization": f"Bearer {tok}"},
    )
    sc = r.json()["result"]["structuredContent"]
    # a refusal on a namespace that exists is the role refusal, NO_REPO_ACCESS its reason
    assert sc["code"] == "AUTH_INSUFFICIENT" and sc["reason"] == "NO_REPO_ACCESS"
    assert "beta" in json.dumps(sc)


def test_the_description_stays_small() -> None:
    """Both examples shown, with and without the read-only sentence."""
    for writes in (True, False):
        text = mcp_op.loom_op_description(set(), writes=writes)
        assert len(json.dumps({**mcp_op.DESCRIPTOR, "description": text})) // 4 <= 260


@pytest.mark.parametrize(
    "toolset", ["core", "coding", "atomic", "tasks", "tracker", "readonly", "all"]
)
def test_loom_op_text_is_built_for_its_listing(
    toolset: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listed text is the one built for this listing: every op it names,
    the example call's included, is one the listing does not show and loom_op
    routes on it."""
    monkeypatch.setattr(settings, "mcp_code_tools", True)
    tools = asyncio.run(_tools_descriptor(toolset=toolset))
    names = {d["name"] for d in tools}
    text = next(d["description"] for d in tools if d["name"] == "loom_op")
    assert text == mcp_op.loom_op_description(names, writes=mcp_op.routes_writes(toolset))
    named = set(re.findall(r'"op": "([a-z_]+(?:\.[a-z_]+)+)"', text))
    named |= set(re.findall(r"\(([a-z_]+\.[a-z_]+)\)", text))
    assert "memory.related" in named
    # the example call's arguments are what memory.related takes
    example = json.loads(re.search(r'(\{"op": "memory\.related".*?\}\})', text).group(1))
    model = OPERATIONS_BY_NAME["memory.related"].input_model
    model.model_validate({"org": "o", "namespace": "n", "agent": "a", **example["arguments"]})
    assert set(example["arguments"]) <= set(model.model_fields)
    for op in named:
        assert OPERATIONS_BY_NAME[op].mcp_tool_name not in names, (toolset, op)
        assert mcp_op.reachable(OPERATIONS_BY_NAME[op], toolset), (toolset, op)
    assert ("Run a Loom read op" in text) == (toolset == "readonly")
    # both examples are reads that `all` and `readonly` list as tools
    expected = {"all": set(), "readonly": set()}.get(toolset, {"memory.evidence", "memory.digests"})
    assert named - {"memory.related"} == expected, toolset


def _hold_answer(op_name: str, inp: Any) -> Any:
    """What a patched hold op answers: one active hold H-1 in the call's namespace."""
    from server.knowledge.api import models_legal_holds as m

    hold = m.Hold(
        hold_id="H-1",
        namespace=inp.namespace,
        state="active",
        reason="Matter 2026-14",
        targets=[m.HoldTargetOut(kind="source", value="weekly", source_state="live", title="")],
        placed_by="human:ana@acme.com",
        placed_at=None,
        coverage=[m.TargetCoverage(target="source:weekly", documents=3)],
        documents=3,
    )
    if op_name == "knowledge.legal_hold.place":
        return m.KnowledgeLegalHoldPlaceOutput(hold=hold, placed=False)
    if op_name == "knowledge.legal_hold.list":
        return m.KnowledgeLegalHoldListOutput(holds=[hold], placement="not_in_release")
    return m.KnowledgeLegalHoldGetOutput(hold=hold)


def test_a_namespace_admin_places_lists_and_reads_holds_and_never_changes_one_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Placing, listing and reading a legal hold run through loom_op as a listed call does;
    changing and releasing one are a person's, refused before any handler runs."""
    from server.core import grant_cache
    from server.operations.base import grant_rank

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={"legal": grant_rank("admin")})

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    ran: list[str] = []
    for name in (
        "knowledge.legal_hold.place",
        "knowledge.legal_hold.list",
        "knowledge.legal_hold.get",
        "knowledge.legal_hold.update",
        "knowledge.legal_hold.release",
    ):
        op = OPERATIONS_BY_NAME[name]

        async def _handler(inp: Any, name: str = name) -> Any:
            ran.append(name)
            return _hold_answer(name, inp)

        monkeypatch.setitem(
            mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, dataclasses.replace(op, handler=_handler)
        )

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": "acme", "namespace": "legal", "agent": "a"}

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    tok = mint_token(
        subject="human:ana@acme.com",
        org="acme",
        namespaces=["legal"],
        roles=[],
        ns_roles={"legal": "admin"},
        ttl_seconds=300,
    )
    client = _client(monkeypatch, authed=True)

    def post(op_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        r = client.post(
            "/mcp", json=_call(op_name, arguments), headers={"Authorization": f"Bearer {tok}"}
        )
        return r.json()["result"]

    place = {"reason": "Matter 2026-14", "targets": [{"kind": "source", "value": "weekly"}]}
    for name, arguments in (
        ("knowledge.legal_hold.place", {**place, "dry_run": True}),
        ("knowledge.legal_hold.list", {}),
        ("knowledge.legal_hold.get", {"hold_id": "H-1"}),
    ):
        body = post(name, arguments)
        assert not body.get("isError"), (name, body)
        answered = body["structuredContent"]
        hold = answered["hold"] if "hold" in answered else answered["holds"][0]
        assert (hold["hold_id"], hold["namespace"]) == ("H-1", "legal"), name
    assert ran == [
        "knowledge.legal_hold.place",
        "knowledge.legal_hold.list",
        "knowledge.legal_hold.get",
    ]
    for name, arguments in (
        ("knowledge.legal_hold.update", {"hold_id": "H-1", "reason": "Matter 2026-15"}),
        ("knowledge.legal_hold.release", {"hold_id": "H-1"}),
    ):
        refused = post(name, arguments)
        assert refused["isError"], name
        assert refused["structuredContent"]["code"] == "OP_NOT_ON_MCP", name
        # the listing marks an unlisted op it routes with "(via loom_op)"
        instead = refused["structuredContent"]["instead"].replace(" (via loom_op)", "")
        assert instead == mcp_op._INSTEAD[name]
        assert instead.startswith("only a namespace admin changes or releases a legal hold")
    assert len(ran) == 3  # neither refused op's handler ran
    listed = {r["op"] for r in mcp_op.catalog("legal hold", limit=1000)["ops"]}
    assert {"knowledge.legal_hold.place", "knowledge.legal_hold.list"} <= listed
    assert not listed & {"knowledge.legal_hold.update", "knowledge.legal_hold.release"}
