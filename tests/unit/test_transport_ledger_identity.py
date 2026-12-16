"""A request's spans, its model calls and its budget row name the identity of its op
ledger row, on both transports.

The op ledger row is filed under `ledger_identity`: the agent, user and session the
request names, and for a token pinned to a user that user, whatever the request names.
Over HTTP the request's spans and its model calls carry that row's agent, user and
session; over MCP the validated input's fields come first and the row's fill what the
input leaves out. A request whose ledger user is unset is published under the token's
subject. The tenant of the published identity is the one the gate authorized. The budget
row of a call names the ledger row's agent.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.llm import customer
from server.observability import genai, otel
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import http as http_mod
from server.transport import mcp_call, post_rows
from server.transport._common import ledger_identity
from tests.unit.mcp_probe import serve_probe

TENANT = {"org": "acme", "namespace": "n"}
DOCUMENT = {**TENANT, "source_uri": "doc://a"}
MEMORY = {**TENANT, "agent": "planner", "memory_key": "k"}


@dataclasses.dataclass
class _Served:
    """One registry op on both transports, with what each call published."""

    op: Any
    http: TestClient
    tokens: dict[str, Any]
    # Per handler run: the published user, the model call's user, the ledger row's user.
    users: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    # Per span stamp: org, namespace, agent, user, session.
    stamps: list[tuple[Any, ...]] = dataclasses.field(default_factory=list)
    # Per call: the transport and the agent of its post-handler rows.
    row_agents: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    sent: dict[str, Any] = dataclasses.field(default_factory=dict)

    def over_http(self, body: dict[str, Any]) -> None:
        self.sent = dict(body)
        answered = self.http.post(
            f"/v1/{self.op.name}", json=self.sent, headers={"Authorization": "Bearer alice"}
        )
        assert answered.status_code == 200, answered.text

    def over_mcp(self, body: dict[str, Any]) -> None:
        self.sent = dict(body)
        out = asyncio.run(
            mcp_call._call_tool(
                1,
                {"name": self.op.mcp_tool_name, "arguments": self.sent},
                auth=self.tokens["alice"],
                mcp_session_id="conn-9",
            )
        )
        assert out["result"]["isError"] is False, out


def _serve(monkeypatch: pytest.MonkeyPatch, name: str, **token: Any) -> _Served:
    """Registry op `name` with a recording handler, called by a token with subject
    `svc-pinned` and the read scope fields of `token`."""
    probe = serve_probe(monkeypatch)
    base = OPERATIONS_BY_NAME[name]

    async def handler(input: Any) -> Any:
        served.users.append(
            (
                genai.request_identity().get("user_id", ""),
                customer.attribution().user_id,
                ledger_identity(served.op.name, served.sent)["user_id"],
            )
        )
        return base.output_model.model_construct()

    op = dataclasses.replace(base, handler=handler)
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    app = FastAPI()
    app.include_router(http_mod.build_router())
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, op)
    probe["tokens"]["alice"] = dataclasses.replace(
        probe["tokens"]["alice"], subject="svc-pinned", **token
    )
    served = _Served(op=op, http=TestClient(app), tokens=probe["tokens"])

    stamp = otel.set_loom_attributes

    def spy(**kw: Any) -> None:
        served.stamps.append(
            tuple(kw.get(k) for k in ("org", "namespace", "agent", "user_id", "session_id"))
        )
        stamp(**kw)

    monkeypatch.setattr(otel, "set_loom_attributes", spy)

    async def rows(op_: Any, **kw: Any) -> None:
        served.row_agents.append((kw["transport"], kw["agent"]))

    monkeypatch.setattr(post_rows, "post_handler_rows", rows)
    monkeypatch.setattr(http_mod, "post_handler_rows", rows)
    return served


def _tenant_and_user(stamp: tuple[Any, ...]) -> tuple[Any, ...]:
    return (stamp[0], stamp[1], stamp[3])


@pytest.mark.parametrize(
    ("name", "read_scope", "body"),
    [
        pytest.param("knowledge.get", "own_user", DOCUMENT, id="names-no-user"),
        pytest.param(
            "knowledge.get", "own_user", {**DOCUMENT, "user_id": "dana"}, id="input-has-no-user"
        ),
        pytest.param("memory.get", "own_user", MEMORY, id="input-has-a-user"),
        pytest.param("cost.budget_status", "own_session", TENANT, id="scope-unresolved"),
    ],
)
def test_a_pinned_tokens_call_is_published_as_its_user_on_both_transports(
    monkeypatch: pytest.MonkeyPatch, name: str, read_scope: str, body: dict[str, Any]
) -> None:
    """A token pinned to a user is published as that user: its spans, its model calls
    and its ledger row name one user, and the tenant is the gate's."""
    served = _serve(monkeypatch, name, read_scope=read_scope, read_user_id="erin")
    as_erin = ("erin", "erin", "erin")
    served.over_http(body)
    assert served.users == [as_erin]
    # The endpoint's first stamp is the token's, before the body is read; the stamp of
    # the admitted call replaces it on the same spans.
    assert _tenant_and_user(served.stamps[-1]) == ("acme", "n", "erin")
    over_http = len(served.stamps)
    served.over_mcp(body)
    assert served.users == [as_erin, as_erin]
    # Before the handler and after it.
    assert [_tenant_and_user(s) for s in served.stamps[over_http:]] == [("acme", "n", "erin")] * 2


@pytest.mark.parametrize(
    ("name", "body", "user"),
    [
        pytest.param("knowledge.get", DOCUMENT, "svc-pinned", id="names-no-user"),
        pytest.param("knowledge.get", {**DOCUMENT, "user_id": "dana"}, "dana", id="names-a-user"),
        pytest.param("memory.get", {**MEMORY, "user_id": "dana"}, "dana", id="input-has-a-user"),
    ],
)
def test_a_token_with_no_pin_is_published_as_the_user_it_names_else_its_subject(
    monkeypatch: pytest.MonkeyPatch, name: str, body: dict[str, Any], user: str
) -> None:
    served = _serve(monkeypatch, name)
    served.over_http(body)
    served.over_mcp(body)
    ledger_user = body.get("user_id", "-")
    assert served.users == [(user, user, ledger_user)] * 2


def test_an_http_call_that_names_no_session_is_published_with_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unset sentinel never becomes a session named "-"."""
    served = _serve(monkeypatch, "knowledge.get")
    served.over_http(DOCUMENT)
    assert served.stamps[-1] == ("acme", "n", "-", "svc-pinned", None)


@pytest.mark.parametrize(
    ("name", "body", "agent"),
    [
        # An op whose input has no agent field.
        pytest.param("knowledge.get", {**DOCUMENT, "agent": "planner"}, "planner", id="no-field"),
        pytest.param("knowledge.get", DOCUMENT, "-", id="no-field-unnamed"),
        # An op whose input defaults the agent to "*".
        pytest.param("procedure.list", {**TENANT, "agent": "planner"}, "planner", id="any-agent"),
        pytest.param("procedure.list", TENANT, "-", id="any-agent-unnamed"),
    ],
)
def test_the_budget_row_names_the_ledger_rows_agent_on_both_transports(
    monkeypatch: pytest.MonkeyPatch, name: str, body: dict[str, Any], agent: str
) -> None:
    served = _serve(monkeypatch, name)
    served.over_http(body)
    assert ledger_identity(name, body)["agent"] == agent
    served.over_mcp(body)
    assert served.row_agents == [("http", agent), ("mcp", agent)]


@pytest.mark.parametrize(
    ("name", "body", "agent"),
    [
        # The connection's agent is filled into the call, so the ledger row names it.
        pytest.param("procedure.list", TENANT, "cli", id="filled"),
        # An update narrows by agent only when the call names one: its arguments carry
        # an empty agent, which the row writes as the unset sentinel.
        pytest.param("memory.update", {**TENANT, "memory_key": "k", "value": "v"}, "-", id="empty"),
    ],
)
def test_the_mcp_budget_row_of_a_connection_with_an_agent_default(
    monkeypatch: pytest.MonkeyPatch, name: str, body: dict[str, Any], agent: str
) -> None:
    served = _serve(monkeypatch, name)

    async def defaults(auth: Any, client_name: str | None = None) -> dict[str, Any]:
        return {**TENANT, "agent": "cli"}

    monkeypatch.setattr(mcp_call, "_caller_defaults", defaults)
    served.over_mcp(body)
    assert served.row_agents == [("mcp", agent)]
