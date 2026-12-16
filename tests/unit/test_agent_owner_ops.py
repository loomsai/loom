"""An agent settles the conflicts of its own namespace.

`conflicts.resolve` needs ADMIN. An agent holds the owner's admin grant on its own
namespace, and its token names that namespace as a writer's. The transports' gate
(`authorize_op`) admits it to an owner's op there (`agents.owns`) once the ordinary
gate refused the role, while the grant is live. Nothing else widens: not a namespace it
was lent or granted, not another admin op, not a restricted namespace, not a token that
may not write there, not a person, not another org's agent of the same name.

A token narrowed to its own user or session settles nothing, the owning agent's
included: a resolve decides rows of every user in the namespace, so the read scope gate
refuses it on both transports once the role gate admitted the call. Such a token lists
the conflicts of its own rows.

The gate is the real one; the grant cache is faked as one table. Each condition of the
rule has a case that only that condition refuses.
"""

from __future__ import annotations

import dataclasses
import time
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import agents, authz
from server.auth.context import set_current_auth
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo, mint_token
from server.code.app import member_writes
from server.core import grant_cache
from server.core.errors import AuthInsufficientError
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import (
    NARROW_SAFE_OPS,
    SCOPED_OPS,
    WHOLE_NAMESPACE,
    ReadFilters,
    bind_request_read_filters,
)
from server.memory.api.models_conflicts import ConflictsResolveInput
from server.operations.base import Role, grant_rank
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates

ORG = "acme"
HOME = "fleet-a"
OTHER = "fleet-b"
RESOLVE = OPERATIONS_BY_NAME["conflicts.resolve"]


def _agent(org: str = ORG) -> AuthInfo:
    """Agent `a` of trust `fleet`, as its exchange mints it, with `fleet-b` as a writer."""
    return AuthInfo(
        subject="sa:fleet:a",
        org=org,
        namespaces=(HOME, OTHER),
        roles=(),
        is_service_account=True,
        ns_roles=((HOME, "writer"), (OTHER, "writer")),
        parent_subjects=("sa:fleet",),
    )


def _person() -> AuthInfo:
    return AuthInfo(
        subject="bob", org=ORG, namespaces=(HOME,), roles=(Role.WRITER,), is_service_account=False
    )


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    """(subject, namespace) → the live grant role."""
    table = {
        ("sa:fleet:a", HOME): "admin",
        ("sa:fleet:a", OTHER): "writer",
        ("bob", HOME): "writer",
    }

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        ranks = {ns: grant_rank(role) for (who, ns), role in table.items() if who == subject}
        return grant_cache.GrantMap(ranks=ranks)

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    return table


async def _call(auth: AuthInfo, op: str = "conflicts.resolve", namespace: str = HOME) -> None:
    await member_writes.authorize_op(auth, OPERATIONS_BY_NAME[op], org=ORG, namespace=namespace)


async def test_the_owner_op_needs_admin() -> None:
    assert RESOLVE.required_role is Role.ADMIN
    assert agents.OWNER_OPS == {RESOLVE.name}


async def test_an_agent_resolves_on_its_own_namespace(grants) -> None:
    await _call(_agent())


async def test_an_agent_is_refused_on_a_namespace_it_was_lent(grants) -> None:
    with pytest.raises(PermissionError):
        await _call(_agent(), namespace=OTHER)


async def test_an_admin_grant_on_another_namespace_is_no_ownership(grants) -> None:
    # Only the namespace the subject names is the agent's own.
    grants[("sa:fleet:a", OTHER)] = "admin"
    with pytest.raises(PermissionError):
        await _call(_agent(), namespace=OTHER)


@pytest.mark.parametrize(
    "op",
    ["memory.unlock", "blacklist.remove", "memory.dedup_resolve", "conflicts.allowlist_remove"],
)
async def test_another_admin_op_stays_refused_on_its_own_namespace(grants, op: str) -> None:
    assert OPERATIONS_BY_NAME[op].required_role is Role.ADMIN
    with pytest.raises(PermissionError):
        await _call(_agent(), op)


@pytest.mark.parametrize("role", ["writer", "viewer", ""])
async def test_a_lowered_or_revoked_owner_grant_refuses(grants, role: str) -> None:
    grants[("sa:fleet:a", HOME)] = role  # "": revoked, the row stays at no rank
    with pytest.raises(PermissionError):
        await _call(_agent())


async def test_a_subject_that_never_held_the_grant_is_refused(grants) -> None:
    # No row caps the claim, so the token still writes; the name alone owns nothing.
    del grants[("sa:fleet:a", HOME)]
    await authz.check_authorized(_agent(), Role.WRITER, org=ORG, namespace=HOME)
    with pytest.raises(PermissionError):
        await _call(_agent())


async def test_a_token_that_may_not_write_there_is_refused(grants) -> None:
    read_only_at_home = dataclasses.replace(_agent(), write_namespaces=(OTHER,))
    with pytest.raises(PermissionError):
        await _call(read_only_at_home)


async def test_a_restricted_namespace_is_not_settled_this_way(
    grants, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def restricted(org: str, namespace: str) -> bool:
        return namespace == HOME

    async def direct_grant(org: str, namespace: str, subject: str) -> Role | None:
        return authz.rank_role(grant_rank(grants.get((subject, namespace), "")))

    monkeypatch.setattr(authz, "may_be_restricted", restricted)
    monkeypatch.setattr(authz, "grant_role_for", direct_grant)
    # The restricted gate passes the agent as a writer, and still nothing widens.
    await authz.check_authorized(_agent(), Role.WRITER, org=ORG, namespace=HOME)
    with pytest.raises(PermissionError):
        await _call(_agent())


async def test_a_directory_that_cannot_be_read_refuses(
    grants, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Whether the namespace is restricted is unknown, so it counts as restricted.
    class _Unread:
        async def is_restricted(self, org: str, namespace: str) -> bool:
            raise ClassificationUnavailable("the directory was not read")

    monkeypatch.setattr(authz, "directory", lambda: _Unread())
    assert await authz.may_be_restricted(ORG, HOME)
    assert not await agents.owns(_agent(), RESOLVE.name, ORG, HOME)
    with pytest.raises(PermissionError):
        await _call(_agent())


async def test_a_writer_who_is_no_agent_is_refused(grants) -> None:
    with pytest.raises(PermissionError):
        await _call(_person())


@pytest.mark.parametrize("org", ["other", "*"])
async def test_a_token_of_another_org_or_of_every_org_is_refused(grants, org: str) -> None:
    with pytest.raises(PermissionError):
        await _call(_agent(org=org))


async def test_owns_is_false_without_a_principal_or_a_target(grants) -> None:
    assert not await agents.owns(None, RESOLVE.name, ORG, HOME)
    assert not await agents.owns(_agent(), RESOLVE.name, ORG, None)
    assert not await agents.owns(_agent(), RESOLVE.name, None, HOME)


# ---- A token narrowed to its own user or session ----

NARROWED: dict[str, dict[str, str]] = {
    "own-user": {"read_scope": "own_user"},
    "own-user-pinned": {"read_scope": "own_user", "read_user_id": "u1"},
    "pinned": {"read_user_id": "u1"},
    "own-session": {"read_scope": "own_session"},
    "own-session-pinned": {"read_scope": "own_session", "read_user_id": "u1"},
}


@pytest.fixture
def _unbound():
    yield
    set_current_auth(None)
    bind_request_read_filters(None, WHOLE_NAMESPACE)


def test_a_resolve_is_no_op_of_a_narrowed_token_and_the_list_is() -> None:
    assert RESOLVE.name not in SCOPED_OPS and RESOLVE.name not in NARROW_SAFE_OPS
    assert "conflicts.list" in SCOPED_OPS


@pytest.mark.parametrize("claims", NARROWED.values(), ids=list(NARROWED))
async def test_the_role_gate_admits_a_narrowed_owner_and_the_read_scope_gate_refuses_it(
    grants, _unbound, claims: dict[str, str]
) -> None:
    # Ownership is the role gate's question and no matter of the read scope: the narrowed
    # token of the owning agent passes it. The gate that runs next refuses the resolve.
    narrowed = dataclasses.replace(_agent(), **claims)
    await _call(narrowed)
    body = ConflictsResolveInput(org=ORG, namespace=HOME, memory_id="m1", decision="allow")
    with pytest.raises(AuthInsufficientError, match="read scope"):
        gates.read_scope(RESOLVE, narrowed, body)
    # An admin's narrowed token is refused the same way, and neither whole one is.
    admin = AuthInfo(
        subject="carol", org=ORG, namespaces=(HOME,), roles=(Role.ADMIN,), is_service_account=False
    )
    with pytest.raises(AuthInsufficientError, match="read scope"):
        gates.read_scope(RESOLVE, dataclasses.replace(admin, **claims), body)
    for whole in (_agent(), admin):
        assert gates.read_scope(RESOLVE, whole, body) == body


def _token(**narrowing: str) -> str:
    """Agent `a` of trust `fleet`, as its exchange mints it, narrowed by `narrowing`."""
    now = int(time.time())
    return mint_token(
        subject="sa:fleet:a",
        org=ORG,
        namespaces=[HOME],
        roles=[],
        ns_roles={HOME: "writer"},
        ttl_seconds=300,
        is_service_account=True,
        parent_subjects=["sa:fleet"],
        parent_iats=[now],
        issued_at=now,
        **narrowing,
    )


@pytest.fixture
def served(grants, _unbound, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`conflicts.resolve` and `conflicts.list` on both transports, behind the real
    gates. The handlers are faked: each records its op and the read scope it runs under."""
    import server.transport.mcp as mcp
    import server.transport.mcp_call as mcp_call
    from server.transport import http as http_mod

    ran: list[tuple[str, ReadFilters]] = []

    def fake(name: str) -> Any:
        op = OPERATIONS_BY_NAME[name]

        async def handler(inp: Any) -> Any:
            ran.append((name, request_scope()))
            if name == RESOLVE.name:
                return op.output_model(
                    resolved=True, decision=inp.decision, affected_memory_ids=[inp.memory_id]
                )
            return op.output_model(rows=[])

        return dataclasses.replace(op, handler=handler)

    ops = [fake(RESOLVE.name), fake("conflicts.list")]

    async def defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": ORG, "namespace": HOME, "agent": "a"}

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", ops)
    for op in ops:
        monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, op)
    monkeypatch.setattr(mcp_call, "_caller_defaults", defaults)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    # What an admitted call leaves in the store, and a subject's first contact: no gate.
    monkeypatch.setattr(gates, "admitted", nothing)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", nothing)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    mcp.attach(app)
    client = TestClient(app)

    def http(token: str, op: str, body: dict[str, Any]) -> tuple[str, str]:
        """The refusal's code and message; two empty strings for an answer."""
        r = client.post(
            f"/v1/{op}",
            json={"org": ORG, "namespace": HOME, **body},
            headers={"Authorization": f"Bearer {token}"},
        )
        if r.status_code == 200:
            return "", ""
        detail = r.json()["detail"]
        return detail["code"], detail["message"]

    def over_mcp(token: str, op: str, body: dict[str, Any]) -> tuple[str, str]:
        call = {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": {"op": op, "arguments": body}},
        }
        r = client.post("/mcp", json=call, headers={"Authorization": f"Bearer {token}"})
        result = r.json()["result"]
        if not result.get("isError"):
            return "", ""
        return result["structuredContent"]["code"], result["content"][0]["text"]

    return {"ran": ran, "http": http, "mcp": over_mcp}


SETTLE = {"memory_id": "m1", "decision": "allow"}


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_owning_agent_settles_over_both_transports(
    served: dict[str, Any], transport: str
) -> None:
    assert served[transport](_token(), RESOLVE.name, SETTLE) == ("", "")
    assert served["ran"] == [(RESOLVE.name, WHOLE_NAMESPACE)]


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("claims", NARROWED.values(), ids=list(NARROWED))
def test_a_narrowed_token_of_the_owning_agent_settles_nothing(
    served: dict[str, Any], transport: str, claims: dict[str, str]
) -> None:
    code, message = served[transport](_token(**claims), RESOLVE.name, SETTLE)
    assert code == "AUTH_INSUFFICIENT"
    assert "read scope" in message  # the read scope gate's refusal, not the role gate's
    assert served["ran"] == []  # refused before the handler, so nothing is read or written


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_narrowed_token_is_refused_for_its_role_once_the_owner_grant_is_lowered(
    served: dict[str, Any], grants, transport: str
) -> None:
    # The role gate runs first: without the owner grant the refusal is the role's.
    grants[("sa:fleet:a", HOME)] = "writer"
    code, message = served[transport](_token(read_user_id="u1"), RESOLVE.name, SETTLE)
    assert code == "AUTH_INSUFFICIENT" and "read scope" not in message
    assert served["ran"] == []


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_token_pinned_to_a_user_lists_the_conflicts_of_that_users_rows(
    served: dict[str, Any], transport: str
) -> None:
    pinned = _token(read_scope="own_user", read_user_id="u1")
    assert served[transport](pinned, "conflicts.list", {}) == ("", "")
    assert served["ran"] == [("conflicts.list", ReadFilters("own_user", "u1", None))]
