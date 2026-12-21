"""A code/tracker refusal says who, which index, how to get
in, and that retrying on another connection will not help."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.transport.mcp_auth as mcp_auth
import server.transport.mcp_call as mcp_call
from server.auth import authz
from server.auth.authz import UNWIELDED_NOTE, ActedForRefused
from server.auth.jwt import AuthInfo
from server.core.naming import RESERVED_REFUSED
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import access_refusal as ar
from server.transport import namespace_resolve as nr
from server.transport.mcp_op import TOOLS_BY_NAME
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import principal


def _person() -> AuthInfo:
    return principal(
        Role.WRITER, org="clickhouse", subject="avery@example.com", service_account=False
    )


def test_a_self_signup_token_is_told_to_claim_or_mint() -> None:
    machine = principal(
        Role.WRITER, org="clickhouse", subject="sa:agent-ubuntu-box-claude-c-2cfdb3"
    )
    body = ar.refusal(machine, "clickhouse", "code-loom", noted=False)
    assert body["code"] == "AUTH_INSUFFICIENT" and body["reason"] == "NO_REPO_ACCESS"
    assert body["retry"] is False and body["namespace"] == "code-loom"
    assert "clickhouse/code-loom" in body["error"] and "do not retry" in body["error"]
    assert "claim-*.txt" in body["error"] and "loom mint-token --save" in body["error"]


def test_a_person_is_told_to_request_the_grant() -> None:
    body = ar.refusal(_person(), "clickhouse", "code-loom", noted=False)
    assert "dashboard's Repositories page" in body["error"] and "claim" not in body["error"]


async def test_a_tracker_refusal_names_repositories_and_the_namespaces_page() -> None:
    auth = _person()
    by_op = (
        await mcp_call.forbidden_result(
            OPERATIONS_BY_NAME["tracker.item"],
            PermissionError("cannot access"),
            auth,
            "clickhouse",
            "tracker-loom",
        )
    )["structuredContent"]["error"]
    by_tool = mcp_auth._not_accessible_result(
        "loom_tracker_search", auth, "tracker-loom", org="clickhouse"
    )["structuredContent"]["error"]
    for text in (by_op, by_tool):
        assert "the dashboard's Repositories page" in text
        assert (
            "for a tracker namespace, search its exact name on the Namespaces in your org page"
            in text
        )


async def test_role_check_refusal_on_a_code_op_is_actionable() -> None:
    auth = principal(Role.WRITER, org="clickhouse", subject="sa:agent-x")
    out = await mcp_call.forbidden_result(
        OPERATIONS_BY_NAME["code.search"],
        PermissionError("cannot access"),
        auth,
        "clickhouse",
        "code-loom",
    )
    sc = out["structuredContent"]
    assert out["isError"] and (sc["code"], sc["reason"]) == ("AUTH_INSUFFICIENT", "NO_REPO_ACCESS")
    mem = await mcp_call.forbidden_result(
        OPERATIONS_BY_NAME["memory.get"], PermissionError("nope"), auth, "clickhouse", "jdoe"
    )
    assert mem["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert "reason" not in mem["structuredContent"]


def test_not_accessible_on_a_code_tool_is_actionable_memory_unchanged() -> None:
    auth = _person()
    code = mcp_auth._not_accessible_result("loom_code_grep", auth, "code-loom", org="clickhouse")
    assert code["structuredContent"]["reason"] == "NO_REPO_ACCESS"
    assert code["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    mem = mcp_auth._not_accessible_result("loom_memory_get", auth, "other", org="clickhouse")
    assert mem["structuredContent"]["code"] == "NAMESPACE_NOT_ACCESSIBLE"


def test_a_refused_collection_points_at_collection_list_and_a_namespace_does_not() -> None:
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    col = mcp_auth._not_accessible_result("loom_memory_get", auth, "col-research", org="clickhouse")
    assert "collection.list" in col["structuredContent"]["error"]
    assert "Find public namespaces to join" not in col["structuredContent"]["error"], (
        "a collection is never joined"
    )
    assert col["content"][0]["text"] == col["structuredContent"]["error"]
    other = mcp_auth._not_accessible_result("loom_memory_get", auth, "other", org="clickhouse")
    assert "collection.list" not in other["structuredContent"]["error"]
    assert mcp_auth.DASHBOARD_REQUEST in other["structuredContent"]["error"]


def test_an_assistant_connection_is_pointed_at_no_tool_it_cannot_call() -> None:
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    col = mcp_auth._not_accessible_result(
        "loom_knowledge_search", auth, "col-research", org="clickhouse", assistant=True
    )
    text = col["structuredContent"]["error"]
    assert "admin" in text
    assert "loom_op" not in text and "loom_search" not in text
    plain = mcp_auth._not_accessible_result(
        "loom_knowledge_search", auth, "other", org="clickhouse", assistant=True
    )
    assert mcp_auth.DASHBOARD_REQUEST in plain["structuredContent"]["error"]
    assert "loom_search" not in plain["structuredContent"]["error"]


def test_someone_elses_personal_collection_gets_no_advice() -> None:
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    personal = mcp_auth._not_accessible_result(
        "loom_memory_get", auth, "col-me-0123456789abcdef", org="clickhouse"
    )
    text = personal["structuredContent"]["error"]
    # A personal collection takes no grant, so the refusal names none.
    assert (
        "grant" not in text
        and "Find public namespaces to join" not in text
        and "collection.list" not in text
    )


def test_a_scoped_token_refused_a_collection_is_told_its_claim_must_name_it() -> None:
    def scoped(ns_roles: tuple[tuple[str, str], ...]) -> AuthInfo:
        return AuthInfo(
            subject="avery@example.com",
            org="clickhouse",
            namespaces=("n",),
            roles=(Role.WRITER,),
            is_service_account=False,
            ns_roles=ns_roles,
        )

    # Both needs, read from the token alone: a claim that names it, and the grant a new
    # token is capped to.
    capped = mcp_auth._not_accessible_result(
        "loom_memory_get", scoped((("n", "writer"),)), "col-research", org="clickhouse"
    )
    text = capped["structuredContent"]["error"]
    assert text == (
        "collection 'col-research' is not in your accessible list: this token's claim must name"
        " it, and 'avery@example.com' must hold a grant of at least viewer on it or a collection"
        " above it (directly, through a group or to everyone)."
    )
    # Its claim already names the collection: the grant is what is missing.
    named = mcp_auth._not_accessible_result(
        "loom_memory_get", scoped((("col-research", "viewer"),)), "col-research", org="clickhouse"
    )
    assert "claim must" not in named["structuredContent"]["error"]
    assert "grant on it" in named["structuredContent"]["error"]
    # Refused in another org: a claim names a collection in its token's org only.
    away = mcp_auth._not_accessible_result(
        "loom_memory_get", scoped((("col-research", "viewer"),)), "col-research", org="elsewhere"
    )
    assert "this token's claim must name it" in away["structuredContent"]["error"]


def test_a_delegated_token_refused_a_collection_is_told_its_creator_needs_a_grant() -> None:
    bot = AuthInfo(
        subject="sa:bot",
        org="clickhouse",
        namespaces=("col-research",),
        roles=(Role.WRITER,),
        is_service_account=True,
        creator="alice",
    )
    text = mcp_auth._not_accessible_result(
        "loom_memory_get", bot, "col-research", org="clickhouse"
    )["structuredContent"]["error"]
    assert "This token's creator must be active and hold a grant on it too." in text
    assert "must mint" not in text


def test_an_unverified_collection_refusal_asks_for_no_grant() -> None:
    """The check itself failed: the agent may hold a grant, so it is not sent to ask."""
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    text = mcp_auth._not_accessible_result(
        "loom_memory_get", auth, "col-research", org="clickhouse", unverified=True
    )["structuredContent"]["error"]
    assert text == "collection 'col-research' is not in your accessible list."


def test_a_claim_capped_delegated_token_is_told_its_creator_needs_a_grant_too() -> None:
    """The MCP screen says what the gate says: the claim, the grant and the creator's."""
    bot = AuthInfo(
        subject="sa:bot",
        org="clickhouse",
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=True,
        creator="alice",
    )
    text = mcp_auth._not_accessible_result(
        "loom_memory_get", bot, "col-research", org="clickhouse"
    )["structuredContent"]["error"]
    assert "this token's claim must name it" in text
    assert text.endswith("This token's creator must be active and hold a grant on it too.")


def test_a_collection_refusal_never_says_to_omit_the_namespace() -> None:
    """A write meant for the collection would land in the default namespace instead."""
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    text = mcp_auth._not_accessible_result("loom_op", auth, "col-handbook", org="clickhouse")[
        "structuredContent"
    ]["error"]
    assert "Omit the namespace" not in text
    assert "collection.list (through loom_op)" in text
    plain = mcp_auth._not_accessible_result("loom_op", auth, "team-x", org="clickhouse")[
        "structuredContent"
    ]["error"]
    assert "Omit the namespace argument" in plain


def test_a_collection_refusal_names_a_collection_never_a_namespace() -> None:
    auth = AuthInfo(
        subject="avery@example.com",
        org="clickhouse",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    for tool in ("loom_op", "loom_memory_get"):
        for name in ("col-handbook", "col-me-0123456789abcdef"):
            text = mcp_auth._not_accessible_result(tool, auth, name, org="clickhouse")[
                "structuredContent"
            ]["error"]
            assert text.startswith(f"collection {name!r} is not in your accessible list")
            assert "namespace 'col-" not in text
    plain = mcp_auth._not_accessible_result("loom_op", auth, "team-x", org="clickhouse")[
        "structuredContent"
    ]["error"]
    assert plain.startswith("namespace 'team-x' is not in your accessible list")


def _third_party_session(**fields: object) -> AuthInfo:
    """A platform admin's session in a third-party client: the role counts as writer."""
    return principal(
        Role.PLATFORM_ADMIN,
        org="clickhouse",
        namespaces=("personal",),
        service_account=False,
        session_id="family-1",
        **fields,
    )


async def test_an_index_refusal_says_why_a_held_platform_admin_does_not_count() -> None:
    """The index refusal replaces the gate's message, so it carries the note itself:
    `/v1/whoami` lists the role as minted. The note reads the token alone, so the gate's
    refusal and the namespace screen's, which also refuses a name that does not exist,
    say the same."""
    session = _third_party_session()
    writer = replace(session, roles=(Role.WRITER,))
    for op, tool, ns in (
        ("code.search", "loom_code_grep", "code-loom"),
        ("tracker.item", "loom_tracker_search", "tracker-loom"),
    ):
        for auth, noted in ((session, True), (writer, False)):
            by_op = (
                await mcp_call.forbidden_result(
                    OPERATIONS_BY_NAME[op], PermissionError("refused"), auth, "clickhouse", ns
                )
            )["structuredContent"]["error"]
            by_tool = mcp_auth._not_accessible_result(tool, auth, ns, org="clickhouse")[
                "structuredContent"
            ]["error"]
            assert by_op == by_tool
            assert by_op.count(UNWIELDED_NOTE) == int(noted), by_op
            assert by_op.endswith(f". {UNWIELDED_NOTE}") is noted, by_op


def test_a_namespace_or_collection_refusal_says_why_a_held_platform_admin_does_not_count() -> None:
    """The namespace screen gets a yes or no from the gate, not its message, so its own
    refusal carries the note, read from the token alone: the same answer for a namespace or
    collection that does not exist, whether or not the check ran, on every connection."""
    session = _third_party_session()
    # A scoped token's claim caps it on a collection its claim does not name.
    scoped = _third_party_session(ns_roles=(("personal", "admin"),))
    for holder in (session, scoped):
        writer = replace(holder, roles=(Role.WRITER,))
        for ns in ("team-x", "col-team-docs", "col-me-0123456789abcdef"):
            for auth, noted in ((holder, True), (writer, False)):
                for flags in ({}, {"unverified": True}, {"assistant": True}, {"away": True}):
                    text = mcp_auth._not_accessible_result(
                        "loom_memory_get", auth, ns, org="clickhouse", **flags
                    )["structuredContent"]["error"]
                    assert text.count(UNWIELDED_NOTE) == int(noted), (ns, flags, text)
                    assert text.endswith(f". {UNWIELDED_NOTE}") is noted, (ns, flags, text)


async def test_a_refused_subject_or_a_reserved_name_gets_no_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither turns on the role. A refused subject is answered as HTTP answers it, the
    gate's role refusal with the refused subject's reason and no index reason, by the
    namespace screen too; a mirror's or code store's name refuses every token."""
    session = _third_party_session()
    refused = ActedForRefused("the subject this request acts for is revoked or deprovisioned")
    by_op = (
        await mcp_call.forbidden_result(
            OPERATIONS_BY_NAME["code.search"], refused, session, "clickhouse", "code-loom"
        )
    )["structuredContent"]
    assert (by_op["code"], by_op["reason"]) == ("AUTH_INSUFFICIENT", "subject_refused")
    assert UNWIELDED_NOTE not in by_op["error"]

    async def refuse_subject(*_a: Any, **_k: Any) -> None:
        raise refused

    monkeypatch.setattr(authz, "check_authorized", refuse_subject)
    ledgered: list[str] = []
    monkeypatch.setattr(
        mcp_auth, "_ledger_refusal", lambda *_a, **k: ledgered.append(k.get("org", ""))
    )
    for tool, ns in (("loom_memory_get", "team-x"), ("loom_code_grep", "code-loom")):
        call = {"id": 1, "params": {"name": tool, "arguments": {"namespace": ns}}}
        screened = await mcp_auth._screen_tool_call(call, session)
        assert screened is not None
        # The op gate's answer, in one shape on MCP.
        gate = await mcp_call.forbidden_result(
            TOOLS_BY_NAME[tool], refused, session, "clickhouse", ns
        )
        assert screened["result"] == gate
        assert gate["structuredContent"]["error"].endswith(str(refused))
    # Recorded in the org the call acts in, which an org-wide token names.
    args = {"org": "acme", "namespace": "team-x"}
    call = {"id": 1, "params": {"name": "loom_memory_get", "arguments": args}}
    assert await mcp_auth._screen_tool_call(call, replace(session, org="*")) is not None
    assert ledgered == ["clickhouse", "clickhouse", "acme"]
    # A tool that is no op has no op to name: the gate's words alone.
    call = {"id": 1, "params": {"name": "loom_activate", "arguments": {"namespace": "team-x"}}}
    screened = await mcp_auth._screen_tool_call(call, session)
    assert screened is not None
    said = {"error": str(refused), "code": "AUTH_INSUFFICIENT", "reason": "subject_refused"}
    assert screened["result"]["structuredContent"] == said

    reserved = "acl-" + "0" * 24
    screen = mcp_auth._not_accessible_result("loom_memory_get", session, reserved, org="clickhouse")
    assert UNWIELDED_NOTE not in screen["structuredContent"]["error"]
    assert not authz.wielding_admits(session, Role.VIEWER, "clickhouse", reserved)


@pytest.fixture(params=["registry unread", "registry read"])
def code_registry(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Before the code registry's first read the screen refuses a code tool's name as
    given; after it, the screen first resolves the name against the configured
    repositories (`mcp_auth._plane_namespace`)."""
    import server.tracker.domain.namespaces as tracker_ns
    from server.code.domain.index import repos
    from server.identity.app import namespace_classification

    if request.param == "registry read":
        loom = repo_config(org="clickhouse", namespace="code-loom", repo="clickhouse/loom")
        monkeypatch.setattr(repos, "registry_unread", lambda: False)
        monkeypatch.setattr(repos, "configured_repos", lambda: [loom])
        monkeypatch.setattr(tracker_ns, "configured_namespaces", list)
        # The snapshot the gate's read would note: no row's rule is closed.
        monkeypatch.setattr(namespace_classification, "_closed", {"clickhouse": frozenset()})
    else:
        monkeypatch.setattr(repos, "registry_unread", lambda: True)
    state: str = request.param
    return state


async def _screened(tool: str, namespace: str, auth: AuthInfo) -> dict[str, Any]:
    """The MCP namespace screen's answer to `tool` called on `namespace`."""
    args = {"org": "clickhouse", "namespace": namespace}
    call = {"id": 1, "params": {"name": tool, "arguments": args}}
    out = await mcp_auth._screen_tool_call(call, auth)
    assert out is not None, "the call was dispatched"
    result: dict[str, Any] = out["result"]
    return result


@pytest.mark.parametrize("name", ["crs-0123456789abcdef01234567", "acl-89abcdef0123456789abcdef"])
async def test_a_reserved_name_is_refused_with_its_reason_and_no_way_in(
    name: str, code_registry: str
) -> None:
    """No grant, join or other spelling admits a mirror's or a code store's name, so its
    MCP refusal offers none: the text is the gate's reason, which HTTP answers with, in the
    shape the tool's refusal has for any other name."""
    auth = _person()
    with pytest.raises(PermissionError) as gate:
        await authz.check_authorized(auth, Role.VIEWER, org="clickhouse", namespace=name)
    reason = str(gate.value)
    assert reason == RESERVED_REFUSED

    memory = await _screened("loom_memory_get", name, auth)
    assert memory["isError"] and memory["content"][0]["text"] == reason
    assert memory["structuredContent"] == {
        "error": reason,
        "code": "NAMESPACE_NOT_ACCESSIBLE",
        "namespace": name,
    }
    index = {"error": reason, "code": "AUTH_INSUFFICIENT", **ar.reason_fields(name)}
    for tool in ("loom_code_grep", "loom_tracker_search"):
        assert (await _screened(tool, name, auth))["structuredContent"] == index, tool
    # A code call addressed by the connection's code scope reaches the op gate instead.
    by_op = await mcp_call.forbidden_result(
        OPERATIONS_BY_NAME["code.search"], gate.value, auth, "clickhouse", name
    )
    assert by_op["structuredContent"] == index
    assert "grant" not in reason and "dashboard" not in reason


async def test_an_ordinary_name_the_token_cannot_read_keeps_its_way_in(
    code_registry: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the reserved forms lose the advice: a name a grant could admit, or that names
    no repository, is answered as before."""
    auth = _person()
    monkeypatch.setattr(mcp_auth, "_may_read", AsyncMock(return_value=(False, False)))
    memory = (await _screened("loom_memory_get", "team-x", auth))["structuredContent"]
    assert memory["code"] == "NAMESPACE_NOT_ACCESSIBLE"
    assert memory["next"] == mcp_auth.NAMESPACE_NEXT
    assert memory["error"].startswith("namespace 'team-x' is not in your accessible list")
    assert "Omit the namespace argument" in memory["error"]
    assert mcp_auth.DASHBOARD_REQUEST in memory["error"]
    code = (await _screened("loom_code_grep", "code-nope", auth))["structuredContent"]
    if code_registry == "registry read":
        assert code["code"] == nr.UNKNOWN_NAMESPACE and code["did_you_mean"] == ["code-loom"]
    else:
        assert code == ar.refusal(auth, "clickhouse", "code-nope", noted=False)
        assert "dashboard's Repositories page" in code["error"]
