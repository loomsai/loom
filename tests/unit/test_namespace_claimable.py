"""A code repository or tracker source registers a namespace only when it is
free: never registered and holding no data or grant someone else controls, or
soft-deleted and taken back by one of its admins. A soft-deleted namespace keeps
its data and grant rows, so anyone else, a subject whose grant there was revoked
included, would become admin over them; a name in use without a row the same."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth.authz import Role
from server.identity.app import registration
from server.identity.app.directory import IdentityDirectory


@pytest.mark.parametrize(
    ("row", "in_use", "role", "subject", "claimable"),
    [
        (None, False, None, "alice", True),
        (None, True, None, "alice", False),  # data or a grant, and no row
        (None, True, Role.WRITER, "alice", False),
        (None, True, Role.ADMIN, "alice", True),  # already acts there as admin
        # a row: the in-use read is not asked
        ({"active": True, "kind": "code"}, False, Role.ADMIN, "alice", False),
        ({"active": False, "kind": "code"}, False, Role.ADMIN, "alice", True),
        ({"active": False, "kind": "code"}, False, Role.WRITER, "alice", False),
        # revoked there, or never granted
        ({"active": False, "kind": "code"}, False, None, "alice", False),
        ({"active": False, "kind": "code"}, False, Role.ADMIN, "", False),
        # another kind keeps its data under its own rules
        ({"active": False, "kind": "memory"}, False, Role.ADMIN, "alice", False),
    ],
)
def test_a_namespace_is_claimable_only_when_free_or_taken_back_by_its_admin(
    monkeypatch: pytest.MonkeyPatch,
    row: dict[str, Any] | None,
    in_use: bool,
    role: Role | None,
    subject: str,
    claimable: bool,
) -> None:
    async def _row(org: str, namespace: str, **_k: Any) -> dict[str, Any] | None:
        return row

    async def _role(org: str, namespace: str, who: str) -> Role | None:
        return role

    async def _in_use(self: Any, org: str, namespace: str, **_k: Any) -> bool:
        return in_use

    monkeypatch.setattr(registration, "namespace_row", _row)

    async def _in_scope(org: str, namespace: str, required: Role, **_k: Any) -> bool:
        return role is not None and role.value >= required.value

    monkeypatch.setattr("server.auth.authz.grant_role_for", _role)
    monkeypatch.setattr("server.auth.authz.row_reach", _in_scope)
    monkeypatch.setattr(IdentityDirectory, "in_use", _in_use)
    monkeypatch.setattr("server.auth.context.current_caller", lambda: (subject, None))
    monkeypatch.setattr("server.auth.default_namespace.auth_off_subject", lambda: "")
    taken_back = registration.namespace_claimable("acme", "code-x", kinds=("code",))
    assert asyncio.run(taken_back) is claimable


@pytest.mark.parametrize("caller", ["a delegated token", "a token of its own"])
@pytest.mark.parametrize("classification", ["standard", "restricted"])
@pytest.mark.parametrize(
    ("verdict", "claimable"),
    [(True, True), (False, False), (None, False)],
    ids=["the gate admits it", "the gate refuses it", "the gate could not verify"],
)
def test_a_signed_in_caller_takes_back_a_soft_deleted_name_as_the_gate_admits_admin(
    monkeypatch: pytest.MonkeyPatch,
    verdict: bool | None,
    claimable: bool,
    classification: str,
    caller: str,
) -> None:
    """The gate decides the take-back as it decides `namespace.register`, and the
    subject's raw grant decides nothing. A restricted row is handed to the gate's
    snapshot first: the row may be newer than it."""
    from tests.unit.principals import acting_as, principal

    asked: list[Role] = []
    marked: list[bool] = []
    noted: list[str] = []

    async def _row(org: str, namespace: str, **_k: Any) -> dict[str, Any] | None:
        return {"active": False, "kind": "code", "classification": classification}

    async def _reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        asked.append(role)
        return verdict

    async def _raw(*_a: Any, **_k: Any) -> Role | None:
        raise AssertionError("a signed-in caller's raw grant takes nothing back")

    monkeypatch.setattr(registration, "namespace_row", _row)
    monkeypatch.setattr("server.auth.authz.row_reach", _reach)
    monkeypatch.setattr("server.auth.authz.grant_role_for", _raw)
    monkeypatch.setattr(
        "server.auth.fail_closed.note_answered_unverified", lambda: marked.append(True)
    )
    monkeypatch.setattr(
        "server.identity.app.namespace_classification.note_restricted",
        lambda org, namespace: noted.append(namespace),
    )
    extra: dict[str, Any] = {"subject": "alice"}
    if caller == "a delegated token":
        extra = {"subject": "sa:t", "creator": "ann"}
    with acting_as(principal("admin", org="acme", **extra)):
        taken_back = registration.namespace_claimable("acme", "code-x", kinds=("code",))
        assert asyncio.run(taken_back) is claimable
    assert asked == [Role.ADMIN]
    assert marked == ([True] if verdict is None else [])
    assert noted == (["code-x"] if classification == "restricted" else [])


def test_an_unverifiable_admin_check_refuses_a_name_in_use_as_the_server_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`row_reach` answers None when the grant could not be read: the name in use is
    refused, and the request is marked unverified."""
    marked: list[bool] = []

    async def _unverified(*_a: Any, **_k: Any) -> None:
        return None

    async def _in_use(self: Any, org: str, namespace: str, **_k: Any) -> bool:
        return True

    monkeypatch.setattr("server.auth.authz.row_reach", _unverified)
    monkeypatch.setattr(IdentityDirectory, "in_use", _in_use)
    monkeypatch.setattr(
        "server.auth.fail_closed.note_answered_unverified", lambda: marked.append(True)
    )
    assert asyncio.run(registration.refused_as_in_use("acme", "team")) is True
    assert marked == [True]


@pytest.mark.parametrize(
    ("claim", "claimable"),
    [(("*",), False), (("tracker-ops",), True)],
    ids=["a wildcard claim", "a claim naming it"],
)
def test_a_restricted_name_goes_back_only_to_a_token_naming_it(
    monkeypatch: pytest.MonkeyPatch, claim: tuple[str, ...], claimable: bool
) -> None:
    """Through the real gate: an admin token whose subject holds a direct admin grant
    takes a soft-deleted restricted name back only when its claim names it. The gate's
    snapshot has not seen the row yet, so the take-back notes it first."""
    import server.auth.authz as authz
    import server.identity.app.namespace_classification as nc
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo

    async def _row(org: str, namespace: str, **_k: Any) -> dict[str, Any]:
        return {"active": False, "kind": "tracker", "classification": "restricted"}

    async def _grant(org: str, namespace: str, subject: str) -> Role | None:
        return Role.ADMIN if (namespace, subject) == ("tracker-ops", "ops@x") else None

    monkeypatch.setattr(registration, "namespace_row", _row)
    monkeypatch.setattr(authz, "grant_role_for", _grant)
    nc.reset()
    nc._cache["acme"] = (1e12, frozenset())
    set_current_auth(
        AuthInfo(
            subject="ops@x",
            org="acme",
            namespaces=claim,
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    try:
        taken_back = registration.namespace_claimable("acme", "tracker-ops", kinds=("tracker",))
        assert asyncio.run(taken_back) is claimable
    finally:
        set_current_auth(None)
        nc.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["code", "tracker", "qa", "memory"])
async def test_an_add_takes_back_only_a_row_of_its_own_kind(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A soft-deleted row of another kind keeps its data under that kind's rules: a
    repository or tracker source over it finds the name in use."""
    from server.code.app import repo_admin
    from server.tracker.app import sources

    async def _row(org: str, namespace: str, **_k: Any) -> dict[str, Any]:
        return {"active": False, "kind": kind}

    async def _admin(org: str, namespace: str, who: str) -> Role:
        return Role.ADMIN

    monkeypatch.setattr(registration, "namespace_row", _row)
    monkeypatch.setattr("server.auth.authz.grant_role_for", _admin)
    monkeypatch.setattr("server.auth.context.current_caller", lambda: ("alice", None))
    assert await repo_admin._namespace_taken("acme", "code-x") is (kind != "code")
    assert await sources._namespace_taken("acme", "tracker-x") is (kind not in ("tracker", "qa"))
