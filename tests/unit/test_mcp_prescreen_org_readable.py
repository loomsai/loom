"""An org-readable code namespace is admitted the same way over MCP and HTTP.

The gate (`check_authorized`) lets every principal of the org read a code
namespace the deployment marks org-readable, with no grant and no claim.
The MCP pre-dispatch screen must not refuse what the gate admits: it asks
the gate whether the namespace is readable instead of testing the claim and
the grant itself, in the org the call acts in (a tracker question naming no
org acts in the tracker org).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest

from server.auth.authz import check_authorized
from server.auth.jwt import AuthInfo
from server.operations.base import Role
from server.transport.mcp_auth import _screen_tool_call

ORG, CODE_NS = "acme", "code-acme"


@dataclass(frozen=True)
class _Entry:
    classification: str = "standard"
    org_readable: bool = True


class _Directory:
    async def is_restricted(self, org: str, namespace: str) -> bool:
        return False

    def is_restricted_cached(self, org: str, namespace: str) -> bool:
        return False

    def may_be_closed(self, org: str, namespace: str) -> bool:
        return False

    def code_entry(self, org: str, namespace: str) -> _Entry | None:
        return _Entry() if (org, namespace) == (ORG, CODE_NS) else None


@dataclass(frozen=True)
class _Repo:
    org: str
    namespace: str
    repo: str
    git_branch: str = "master"
    classification: str = "standard"


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.auth.directory as directory_mod
    import server.code.domain.index.repos as repos
    import server.tracker.domain.namespaces as tracker_ns

    async def _no_grant(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(directory_mod, "_directory", _Directory())
    monkeypatch.setattr(repos, "configured_repos", lambda: [_Repo(ORG, CODE_NS, "acme/acme")])
    monkeypatch.setattr(tracker_ns, "configured_namespaces", dict)
    monkeypatch.setattr("server.auth.authz.grant_role_for", _no_grant)
    monkeypatch.setattr("server.auth.service_accounts.inheriting_creator", _no_grant)


def _member() -> AuthInfo:
    return AuthInfo(
        subject="bob",
        org=ORG,
        namespaces=("personal-bob",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )


def _call() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_code_search", "arguments": {"namespace": CODE_NS, "query": "x"}},
    }


def test_the_gate_admits_an_org_readable_code_namespace(wired: None) -> None:
    asyncio.run(check_authorized(_member(), Role.VIEWER, ORG, CODE_NS))


def test_the_gate_still_refuses_a_write_there(wired: None) -> None:
    with pytest.raises(PermissionError):
        asyncio.run(check_authorized(_member(), Role.WRITER, ORG, CODE_NS))


def test_the_mcp_screen_admits_what_the_gate_admits(wired: None) -> None:
    assert asyncio.run(_screen_tool_call(_call(), _member())) is None


def test_the_mcp_screen_refuses_another_orgs_token(wired: None) -> None:
    other = AuthInfo(
        subject="eve", org="other", namespaces=(), roles=(Role.WRITER,), is_service_account=False
    )
    req = _call()
    req["params"]["arguments"]["org"] = ORG
    out = asyncio.run(_screen_tool_call(req, other))
    assert out is not None and out["result"]["structuredContent"]["code"] == "ORG_MISMATCH"


def _org_wide() -> AuthInfo:
    return AuthInfo(
        subject="bob",
        org="*",
        namespaces=("personal-bob",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )


def _tracker_question(namespace: str) -> dict[str, Any]:
    arguments = {"namespace": namespace, "numbers": [1]}
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_tracker_item", "arguments": arguments},
    }


@pytest.fixture
def tracker_org(wired: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """`acme` is the tracker org, with `tracker-acme` and `tracker-other`; `bob` holds a
    viewer grant on `acme/tracker-acme` and nothing anywhere else."""
    import server.tracker.domain.namespaces as tracker_ns
    from server.settings import settings

    async def _grant(org: str, namespace: str, subject: str) -> Role | None:
        return Role.VIEWER if (org, namespace, subject) == (ORG, "tracker-acme", "bob") else None

    names = ("tracker-acme", "tracker-other")
    configured = {ns: tracker_ns.TrackerNamespace(org=ORG, namespace=ns) for ns in names}
    monkeypatch.setattr(settings, "tracker_org", ORG)
    monkeypatch.setattr(tracker_ns, "configured_namespaces", lambda: configured)
    monkeypatch.setattr("server.auth.authz.grant_role_for", _grant)


def test_the_mcp_screen_reads_a_tracker_namespace_in_the_tracker_org(
    tracker_org: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tracker question naming no org acts in the tracker org, so the screen reads its
    namespace there, as the gate does: one the token reads only there passes and runs
    there, and one it cannot read there is refused on that org's index."""
    import dataclasses

    from server.settings import settings
    from server.transport import mcp_call
    from tests.unit.ch_fake import RecordingCH

    token = _org_wide()
    req = _tracker_question("tracker-acme")
    assert asyncio.run(_screen_tool_call(req, token)) is None

    op = mcp_call.TOOLS_BY_NAME["loom_tracker_item"]
    ran: list[tuple[str, str]] = []

    async def _handler(inp: Any) -> Any:
        ran.append((inp.org, inp.namespace))
        return op.output_model(items=[], unknown=[])

    async def _defaults(auth: Any, client_name: Any = None) -> dict[str, Any]:
        return {"org": "o", "namespace": "personal-bob", "agent": "a"}

    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, dataclasses.replace(op, handler=_handler)
    )
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    RecordingCH(strict=False).install(monkeypatch)
    result = asyncio.run(mcp_call._call_tool(1, req["params"], auth=token))["result"]
    assert result["isError"] is False, result
    assert ran == [(ORG, "tracker-acme")]

    refused = asyncio.run(_screen_tool_call(_tracker_question("tracker-other"), token))
    assert refused is not None
    body = refused["result"]["structuredContent"]
    assert (body["code"], body["namespace"]) == ("AUTH_INSUFFICIENT", "tracker-other")
    assert f"{ORG}/tracker-other" in body["error"]


_CODE_NAMES = (CODE_NS, "nosuch", "acme/acme", "acme/acme@master")


@pytest.mark.parametrize(
    ("tool", "token_org", "plane_org", "names"),
    [
        ("loom_tracker_item", "other", ORG, ("tracker-other", "nosuch", "other")),
        ("loom_code_search", "other", ORG, _CODE_NAMES),
        # A token with no org, on a deployment with no code org, acts in no org at all.
        ("loom_code_search", "", "", _CODE_NAMES),
    ],
)
def test_the_mcp_screen_confirms_no_name_in_a_plane_org_the_token_may_not_act_in(
    tracker_org: None,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    token_org: str,
    plane_org: str,
    names: tuple[str, ...],
) -> None:
    """A code or tracker call that names no org acts in the plane's org. Where the token
    may not act in it, or the call has no org to act in, every name it gives, one that
    exists, one that does not, and one that would resolve to an index or a branch, gets
    the same refusal on the name as given, as the gate's: never an org's names or a
    suggestion from them."""
    from server.settings import settings
    from server.transport import access_refusal as ar

    monkeypatch.setattr(settings, "code_org", plane_org)
    eve = AuthInfo(
        subject="eve",
        org=token_org,
        namespaces=("personal-eve",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    for name in names:
        arguments = {"namespace": name}
        params = {"name": tool, "arguments": arguments}
        req: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        refused = asyncio.run(_screen_tool_call(req, eve))
        assert refused is not None, name
        # Eve holds no platform_admin, so no refusal of hers carries the note.
        expected = ar.refusal(eve, plane_org, name, noted=False)
        assert refused["result"]["structuredContent"] == expected, name
        assert arguments["namespace"] == name  # nothing was resolved


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("loom_memory_get", {"namespace": "team", "memory_key": "k"}),
        ("loom_tracker_item", {"namespace": "tracker-acme", "numbers": [1]}),
    ],
)
def test_the_mcp_screen_reads_a_filled_calls_namespace_in_the_sign_up_org(
    tracker_org: None, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    """An org-wide token's call naming no org acts in its sign-up org, which the defaults
    fill in: a memory op, and a tracker op where no tracker or code org is set. The screen
    reads its namespace there, so a grant the token holds only there admits it."""
    from server.settings import settings

    async def _grant(org: str, namespace: str, subject: str) -> Role | None:
        held = (org, subject) == (ORG, "bob") and namespace in ("team", "tracker-acme")
        return Role.VIEWER if held else None

    monkeypatch.setattr(settings, "self_signup_org", ORG)
    monkeypatch.setattr(settings, "tracker_org", "")
    monkeypatch.setattr(settings, "code_org", "")
    monkeypatch.setattr("server.auth.authz.grant_role_for", _grant)
    params = {"name": tool, "arguments": dict(arguments)}
    req: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    assert asyncio.run(_screen_tool_call(req, _org_wide())) is None
