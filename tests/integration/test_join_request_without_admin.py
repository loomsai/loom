"""A join request on a namespace nobody administers reaches the org's admins, over real
HTTP against a server that requires auth.

A namespace registered by its first write has an owner row and no grant, so no
namespace admin can decide a request there. The request waits on the org's admins:
`grants.pending_for_me` lists it to an org admin of the same org, marked
`has_admin: false`, and their `grants.approve` takes it. A namespace with an admin keeps
its requests with that admin, and an org admin of another org sees nothing.
A revoked admin grant is no admin, and a namespace restricted or deactivated since a
request leaves the list. A restricted namespace, which no org authority reaches, refuses
a request while it has no admin.
"""

from __future__ import annotations

import secrets
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server

pytestmark = pytest.mark.lite_zero_server_uuid  # each case starts a Loom server of its own

_SECRET = secrets.token_urlsafe(48)
_KID = "default"  # the root secret signs as `default`
_ISS, _AUD = "it-join-without-admin-issuer", "it-join-without-admin-audience"
ORG = unique_org("no-admin")
OTHER = unique_org("no-admin-other")


@pytest.fixture(scope="module")
def base(control_plane_url: str) -> Iterator[str]:
    env = {
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_JWT_SECRET": _SECRET,
        "LOOM_JWT_ISSUER": _ISS,
        "LOOM_JWT_AUDIENCE": _AUD,
        "LOOM_JWT_PUBLIC_KEYS_JSON": "",
        "LOOM_JWT_TRUSTED_ISSUERS": "",
    }
    with loom_server("join-without-admin", env) as url:
        yield url


def _token(sub: str, namespaces: list[str], *, org: str = ORG, **claims: Any) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": sub,
        "org": org,
        "namespaces": namespaces,
        "roles": ["writer"],
        "iss": _ISS,
        "aud": _AUD,
        "iat": now,
        "exp": now + 600,
        "jti": uuid.uuid4().hex,
        **claims,
    }
    return pyjwt.encode(payload, _SECRET, algorithm="HS256", headers={"kid": _KID})


def _org_admin(org: str = ORG) -> str:
    return _token(f"boss-{org}", ["*"], org=org, roles=["org_admin"])


def _call(base: str, op: str, token: str, *, org: str = ORG, **body: Any) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}",
        json={"org": org, **body},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )


def _writes(base: str, token: str, ns: str) -> int:
    return _call(
        base, "memory.set", token, namespace=ns, agent="a", memory_key="t/fact/1", value="x"
    ).status_code


def _waiting(base: str, token: str, ns: str, *, org: str = ORG) -> list[dict[str, Any]]:
    out = _call(base, "grants.pending_for_me", token, org=org)
    assert out.status_code == 200, out.text
    return [r for r in out.json()["rows"] if r["namespace"] == ns]


def _rewrite_directory_row(ch_client: Any, ns: str, replace: str) -> None:
    """An operator's change to `ns`'s directory row (`replace`, a `REPLACE` item), written
    as a later version of it."""
    ch_client.command(
        f"INSERT INTO loom.namespaces SELECT * REPLACE ({replace}, updated_at + 1 AS updated_at)"
        " FROM loom.namespaces FINAL WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": ORG, "ns": ns},
    )


def _request(base: str, subject: str, ns: str) -> str:
    """`subject`'s writer request on `ns`, which leaves them no access while it waits;
    returns their token."""
    token = _token(subject, [ns])
    asked = _call(base, "namespace.join", token, namespace=ns, role="writer")
    assert asked.status_code == 200, asked.text
    assert asked.json()["status"] == "pending", asked.text
    assert _writes(base, token, ns) == 403
    return token


def test_a_request_on_a_namespace_with_no_admin_waits_on_the_org_admin(
    base: str, ch_client: Any
) -> None:
    ns = f"na-{uuid.uuid4().hex[:8]}"
    # Registered by its first write: an owner row, and no grant at all.
    assert _writes(base, _token("sa:harness", ["*"]), ns) == 200
    bob = _request(base, "bob", ns)
    listed = _call(base, "grants.list", _org_admin(), namespace=ns).json()["rows"]
    assert [(r["subject"], r["status"]) for r in listed] == [("bob", "pending")]
    # An admin whose grant was revoked, as an erasure leaves one, is no admin.
    ch_client.command(
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_at,"
        " granted_by, revoked_at, version, status) VALUES"
        " ({org:String}, {ns:String}, 'erased', 'admin', now(), 'o', now(), 1, 'active')",
        parameters={"org": ORG, "ns": ns},
    )

    # The org's admin is shown it; a writer of the org and an org admin of another org
    # are not.
    (row,) = _waiting(base, _org_admin(), ns)
    assert (row["subject"], row["requested_role"], row["has_admin"]) == ("bob", "writer", False)
    assert _waiting(base, _token("carol", ["*"]), ns) == []
    assert _waiting(base, _org_admin(OTHER), ns, org=OTHER) == []
    foreign = _call(base, "grants.pending_for_me", _org_admin(OTHER))
    assert foreign.status_code == 403, foreign.text

    # Its approval takes: bob writes, and nothing waits any more.
    approved = _call(
        base,
        "grants.approve",
        _org_admin(),
        namespace=ns,
        subject="bob",
        decision="approve",
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["role"] == "writer", approved.text
    assert _writes(base, bob, ns) == 200
    assert _waiting(base, _org_admin(), ns) == []


def test_a_restricted_namespace_with_no_admin_refuses_a_request(base: str, ch_client: Any) -> None:
    """No org authority reaches a restricted namespace, so a request there with no admin
    could never be decided: it is refused with 409 `no_admin`, over HTTP and over MCP, and
    nothing is filed."""
    ns = f"rn-{uuid.uuid4().hex[:8]}"
    assert _writes(base, _token("sa:harness", ["*"]), ns) == 200
    # Bob is a viewer by the org admin's approval, then the namespace is restricted.
    bob = _token("bob", [ns])
    asked = _call(base, "namespace.join", bob, namespace=ns, role="viewer")
    assert asked.json()["status"] == "pending", asked.text
    approved = _call(
        base, "grants.approve", _org_admin(), namespace=ns, subject="bob", decision="approve"
    )
    assert approved.status_code == 200, approved.text
    _rewrite_directory_row(ch_client, ns, "'restricted' AS classification")

    refused = _call(base, "namespace.join", bob, namespace=ns, role="writer")
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "no_admin"), detail

    over_mcp = httpx.post(
        f"{base}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "loom_op",
                "arguments": {
                    "op": "namespace.join",
                    "arguments": {"org": ORG, "namespace": ns, "role": "writer"},
                },
            },
        },
        headers={"Authorization": f"Bearer {bob}", "Accept": "application/json"},
        timeout=30.0,
    )
    assert over_mcp.status_code == 200, over_mcp.text
    result = over_mcp.json()["result"]
    refusal = result["structuredContent"]
    assert result["isError"] is True, result
    assert (refusal["code"], refusal["reason"], refusal["status"]) == (
        "PRECONDITION_FAILED",
        "no_admin",
        409,
    ), refusal

    held = ch_client.query(
        "SELECT role, toString(status), pending_role FROM loom.namespace_grants FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND subject = 'bob'",
        parameters={"org": ORG, "ns": ns},
    ).result_rows
    assert held == [("viewer", "active", None)]


@pytest.mark.parametrize(
    "change",
    ["'restricted' AS classification", "false AS active"],
    ids=["restricted", "deactivated"],
)
def test_a_namespace_restricted_or_deactivated_since_the_request_leaves_the_list(
    base: str, ch_client: Any, change: str
) -> None:
    """The org admin's list reads the directory row as it is now: a request waiting on a
    namespace with no admin leaves the list once the namespace is restricted, which no org
    authority reaches, or deactivated."""
    ns = f"rd-{uuid.uuid4().hex[:8]}"
    assert _writes(base, _token("sa:harness", ["*"]), ns) == 200
    _request(base, "bob", ns)
    assert [r["subject"] for r in _waiting(base, _org_admin(), ns)] == ["bob"]
    _rewrite_directory_row(ch_client, ns, change)
    assert _waiting(base, _org_admin(), ns) == []


def test_a_namespace_with_an_admin_keeps_its_requests_with_its_admin(base: str) -> None:
    ns = f"wa-{uuid.uuid4().hex[:8]}"
    ann = _token("ann", ["*"])
    registered = _call(base, "namespace.register", ann, namespace=ns, owner_email="ann")
    assert registered.status_code == 200, registered.text
    _request(base, "bob", ns)

    (row,) = _waiting(base, ann, ns)
    assert (row["subject"], row["requested_role"], row["has_admin"]) == ("bob", "writer", True)
    assert _waiting(base, _org_admin(), ns) == []
