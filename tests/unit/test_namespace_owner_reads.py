"""The owner a first write named reads the namespace's settings (`namespace.get`) with no
role while it may complete the registration (`namespace.owner_reads`), as
`namespace.register` lets it update them: asked only once the role gate refused, and every
refusal but the namespace's stands."""

from __future__ import annotations

from typing import Any

import pytest

import server.identity.app.namespace as ns_mod
from server.auth.jwt import AuthInfo
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.operations.base import Role

ORG = "o"
RAE = "rae@example.com"


def _row(**over: Any) -> dict[str, Any]:
    return {
        "namespace": "rae-team",
        "owner_email": RAE,
        "tags": [AUTO_REGISTER_TAG],
        "active": True,
        "classification": "standard",
        **over,
    }


class _Grants:
    """The read of who else holds a live grant answers `held`."""

    def __init__(self, held: set[str]) -> None:
        self.held = held

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        return [{"namespace": ns} for ns in (params or {}).get("ns", []) if ns in self.held]


def _rae(**kw: Any) -> AuthInfo:
    """A sign-in token: its claim names only the person's own account rows."""
    return AuthInfo(
        subject=RAE,
        org=kw.pop("org", ORG),
        namespaces=("rae",),
        roles=(Role.WRITER,),
        is_service_account=False,
        **kw,
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The registry row, who else holds a grant, and the gate: it refuses the namespace
    and, unless `org_refused`, admits the org alone."""
    import server.auth.authz as authz

    state: dict[str, Any] = {"row": _row(), "held": set(), "org_refused": False}

    async def _registry_row(org: str, namespace: str) -> dict[str, Any] | None:
        if isinstance(state["row"], Exception):
            raise state["row"]
        return state["row"]

    async def _check(
        auth: Any, role: Role, org: Any = None, namespace: Any = None, **_: Any
    ) -> None:
        if namespace is not None or state["org_refused"]:
            raise PermissionError("refused")

    async def _aliases(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject]

    monkeypatch.setattr(ns_mod, "_registry_row", _registry_row)
    monkeypatch.setattr(ns_mod, "get_client", lambda: _Grants(state["held"]))
    monkeypatch.setattr(ns_mod, "subject_aliases", _aliases)
    monkeypatch.setattr(authz, "check_authorized", _check)
    return state


async def test_the_owner_reads_its_namespace(world: dict[str, Any]) -> None:
    assert await ns_mod.owner_reads(_rae(), "namespace.get", ORG, "rae-team")


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"row": None}, "no registry row"),
        ({"row": _row(active=False)}, "a deleted namespace"),
        ({"row": _row(classification="restricted")}, "a restricted namespace"),
        ({"row": _row(owner_email="ann@example.com")}, "another owner"),
        ({"row": _row(tags=["team"])}, "an owner an admin set, not a first write"),
        ({"held": {"rae-team"}}, "someone else joined"),
        ({"org_refused": True}, "the gate refuses the token in the org"),
        ({"row": RuntimeError("down")}, "an unread row"),
    ],
)
async def test_the_refusal_stands(world: dict[str, Any], change: dict[str, Any], why: str) -> None:
    world.update(change)
    assert not await ns_mod.owner_reads(_rae(), "namespace.get", ORG, "rae-team"), why


async def test_only_a_read_of_the_row_and_only_in_the_tokens_own_org(
    world: dict[str, Any],
) -> None:
    assert not await ns_mod.owner_reads(_rae(), "memory.search", ORG, "rae-team")
    assert not await ns_mod.owner_reads(_rae(org="other"), "namespace.get", ORG, "rae-team")
    assert not await ns_mod.owner_reads(None, "namespace.get", ORG, "rae-team")


@pytest.mark.parametrize(
    ("auth", "why"),
    [
        (_rae(ns_roles=(("rae-team", "writer"),)), "a role map"),
        (_rae(write_namespaces=("rae",)), "a write claim that leaves the namespace out"),
        (_rae(creator="sa:rae-cli"), "a delegated token"),
        (_rae(impersonated_by="ops@example.com"), "a subject acted for"),
        (_rae(session_id="client-1"), "a third-party client's session"),
        (
            AuthInfo(
                subject="user:issuer-1:rae",
                org=ORG,
                namespaces=("rae",),
                roles=(Role.WRITER,),
                is_service_account=False,
            ),
            "an end user",
        ),
    ],
)
async def test_a_token_narrower_than_the_owner_reads_nothing(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, why: str
) -> None:
    """The request's own auth is the token asked about: only one its principal uses
    itself, within its write claim, reads the row, as only it completes the registration."""
    import server.auth.authz as authz
    import server.auth.context as ctx

    async def _in_scope(org: str, namespace: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        return True

    monkeypatch.setattr(authz, "row_in_scope", _in_scope)
    monkeypatch.setattr(ctx, "current_auth", lambda: auth)
    assert not await ns_mod.owner_reads(auth, "namespace.get", ORG, "rae-team"), why
    owner = _rae(session_id="dash-1", first_party=True)
    monkeypatch.setattr(ctx, "current_auth", lambda: owner)
    assert await ns_mod.owner_reads(owner, "namespace.get", ORG, "rae-team")


async def test_an_unread_row_counts_the_refusal_as_the_servers(world: dict[str, Any]) -> None:
    from server.auth import fail_closed

    fail_closed.reset()
    world["row"] = RuntimeError("down")
    assert not await ns_mod.owner_reads(_rae(), "namespace.get", ORG, "rae-team")
    assert fail_closed.unreadable()


async def test_the_transports_gate_admits_the_owners_get_and_nothing_else(
    world: dict[str, Any],
) -> None:
    from server.code.app.member_writes import authorize_op
    from server.operations.registry import OPERATIONS_BY_NAME as OPS

    await authorize_op(_rae(), OPS["namespace.get"], org=ORG, namespace="rae-team")
    with pytest.raises(PermissionError):
        await authorize_op(_rae(), OPS["memory.search"], org=ORG, namespace="rae-team")
