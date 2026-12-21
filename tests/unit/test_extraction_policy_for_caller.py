"""Who reads the extraction rules: `extraction_policy.reads_rules`, the gate of
`extraction_policy.get` and of `for_caller`, the policy as a report shows it.

The org's admin reads the org's rules and any namespace's; an admin of a namespace reads
that namespace's; anyone else gets one refusal, the same for every scope and name. A grant
read that fails refuses and is reported as unreadable, not as a refusal; a process copy
too old to trust withholds the policy and names why.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import fail_closed
from server.core import request_work
from server.core.errors import AuthInsufficientError
from server.llm import customer
from server.memory.api.models_extraction_policy import ExtractionPolicyGetInput
from server.memory.app import extraction_policy as ep
from server.operations.base import Role


@pytest.fixture
def admin(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`reads_rules`' two checks stood in: `org` is the org admin's answer and `ns` the
    namespace admin's; `checks` lists each check made, in order, and `filed` each
    namespace a check that passed was asked to file the call's row in."""
    state: dict[str, Any] = {
        "org": True,
        "ns": False,
        "unreadable": False,
        "policy": "Never store PINs.",
        "checks": [],
        "noted": [],
        "filed": [],
    }

    async def _org_admin(org: str) -> bool:
        state["checks"].append(("org", org))
        return bool(state["org"])

    async def row_in_scope(
        org: str, namespace: str, role: Role, *, files_row: bool = False
    ) -> bool:
        state["checks"].append(("namespace", org, namespace, role))
        if state["unreadable"]:
            fail_closed.note_unreadable()
        admitted = bool(state["ns"]) and not state["unreadable"]
        if admitted and files_row:
            state["filed"].append((org, namespace))
        return admitted

    async def effective(org: str, namespace: str) -> str:
        if isinstance(state["policy"], Exception):
            raise state["policy"]
        return str(state["policy"])

    async def note_restricted_access(auth: Any, **kw: Any) -> bool:
        state["noted"].append(kw)
        return True

    async def _output(org: str, namespace: str) -> str:
        return f"answer for {org}/{namespace}"

    monkeypatch.setattr(ep, "_org_admin", _org_admin)
    monkeypatch.setattr(ep, "row_in_scope", row_in_scope)
    monkeypatch.setattr(ep, "effective", effective)
    monkeypatch.setattr(ep, "note_restricted_access", note_restricted_access)
    monkeypatch.setattr(ep, "_output", _output)
    return state


def _get(scope: str, namespace: str = "") -> ExtractionPolicyGetInput:
    return ExtractionPolicyGetInput(org="o", scope=scope, namespace=namespace)  # type: ignore[arg-type]


def _caller(role: Role) -> Any:
    from server.auth.jwt import AuthInfo

    return AuthInfo(
        subject="ada", org="o", namespaces=("team",), roles=(role,), is_service_account=False
    )


@pytest.mark.asyncio
async def test_an_org_admin_reads_the_policy_in_force(admin: dict[str, Any]) -> None:
    assert await ep.for_caller("o", "ns") == ep.CallerPolicy("Never store PINs.", "", "")


@pytest.mark.asyncio
async def test_for_caller_admits_a_namespace_administrator(admin: dict[str, Any]) -> None:
    admin.update(org=False, ns=True)
    assert await ep.for_caller("o", "ns") == ep.CallerPolicy("Never store PINs.", "", "")


@pytest.mark.asyncio
async def test_for_caller_refuses_a_writer(admin: dict[str, Any]) -> None:
    """Fails when the reason leaves out either role that reads the rules."""
    admin["org"] = False
    read = await ep.for_caller("o", "ns")
    assert read.policy is None and read.skipped == ""
    assert read.unavailable == (
        "only the org's admin or an admin of the namespace reads the extraction rules"
    )


@pytest.mark.asyncio
async def test_the_org_admin_check_is_tried_before_the_namespace_one_and_either_admits(
    admin: dict[str, Any],
) -> None:
    """Fails when an org admin pays the namespace check, when the namespace check asks
    for a role other than admin, or when either answer alone does not admit."""
    assert await ep.reads_rules("o", "ns") is True
    assert admin["checks"] == [("org", "o")]
    admin.update(org=False, ns=True, checks=[])
    assert await ep.reads_rules("o", "ns") is True
    assert admin["checks"] == [("org", "o"), ("namespace", "o", "ns", Role.ADMIN)]
    admin["ns"] = False
    assert await ep.reads_rules("o", "ns") is False


@pytest.mark.asyncio
async def test_every_refusal_of_get_is_the_same_error(admin: dict[str, Any]) -> None:
    """Fails when the class, code or message of a refusal depends on the scope or on the
    namespace asked for, or when the message names the namespace."""
    admin["org"] = False
    refusals = []
    for asked in (_get("org"), _get("namespace", "team"), _get("namespace", "made-up")):
        with pytest.raises(AuthInsufficientError) as refused:
            await ep.handle_extraction_policy_get(asked)
        e = refused.value
        refusals.append((type(e), e.code, e.status_code, str(e)))
    assert len(set(refusals)) == 1
    assert refusals[0][1:3] == ("AUTH_INSUFFICIENT", 403)
    assert "team" not in refusals[0][3] and "made-up" not in refusals[0][3]


@pytest.mark.asyncio
async def test_the_org_scope_never_asks_the_namespace_check(admin: dict[str, Any]) -> None:
    """Fails when an admin of a namespace reads the org's rules and the list of every
    namespace that holds a policy."""
    admin.update(org=False, ns=True)
    with pytest.raises(AuthInsufficientError):
        await ep.handle_extraction_policy_get(_get("org", "team"))
    assert admin["checks"] == [("org", "o")]


@pytest.mark.asyncio
async def test_an_org_admin_token_of_every_org_reads_no_orgs_rules() -> None:
    """A token of `*` that holds org_admin is the org admin of no org
    (`authz.org_admin_of`): `extraction_policy.get` of the org's rules refuses it whatever
    its claim, as it refuses anyone but the org's admin, who reads them."""
    from dataclasses import replace

    from server.auth.context import set_current_auth

    set_current_auth(replace(_caller(Role.ORG_ADMIN), org="*", namespaces=("*",)))
    assert await ep._org_admin("o") is False
    with pytest.raises(AuthInsufficientError):
        await ep.handle_extraction_policy_get(_get("org"))
    set_current_auth(_caller(Role.ORG_ADMIN))
    assert await ep._org_admin("o") is True


@pytest.mark.asyncio
async def test_get_notes_a_restricted_read_only_when_admitted(admin: dict[str, Any]) -> None:
    """Fails when a refused read, or a read of the org's rules, leaves the note or files
    the call's row in a namespace; when the org admin's read of a namespace's rules
    leaves no note, or files the row in that namespace; or when the read of an admin of
    the namespace is not filed there by its check, or leaves the handler's note beside
    the row the transport writes for a namespace a check filed the call in
    (`tests/unit/test_restricted_access_row_by_id.py`)."""
    from server.auth.context import set_current_auth

    set_current_auth(_caller(Role.ADMIN))
    admin.update(org=False, ns=False)
    with pytest.raises(AuthInsufficientError):
        await ep.handle_extraction_policy_get(_get("namespace", "team"))
    assert (admin["noted"], admin["filed"]) == ([], [])
    admin["org"] = True
    assert await ep.handle_extraction_policy_get(_get("org")) == "answer for o/"
    assert (admin["noted"], admin["filed"]) == ([], [])
    assert await ep.handle_extraction_policy_get(_get("namespace", "team")) == "answer for o/team"
    assert admin["noted"] == [
        {"op": "extraction_policy.get", "org": "o", "namespace": "team", "transport": "op"}
    ]
    assert admin["filed"] == []
    admin.update(org=False, ns=True, noted=[])
    assert await ep.handle_extraction_policy_get(_get("namespace", "team")) == "answer for o/team"
    assert (admin["noted"], admin["filed"]) == ([], [("o", "team")])


@pytest.mark.asyncio
async def test_an_org_admins_read_of_a_restricted_namespace_leaves_the_row_in_a_cold_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org's admin is admitted on the org alone, which reads no classification, and
    the note reads the org's snapshot. Fails when the row is written only where an
    earlier request filled this process's snapshot."""
    import server.identity.app.namespace_classification as nc
    from server.auth.context import set_current_auth
    from server.settings import settings

    class _Registry:  # the directory rows: `vault` is restricted
        _client = object()

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return [{"namespace": "vault", "restricted": 1, "closed": 0}]

    rows: list[tuple[str, str, str]] = []

    async def _emit(event_type: str, **kw: Any) -> str:
        rows.append((event_type, kw["namespace"], kw["subject"]["op"]))
        return "hash"

    async def _answered(org: str, namespace: str) -> str:
        return "answered"

    monkeypatch.setattr(nc, "_cache", {})  # no request before this one read the org
    monkeypatch.setattr(nc, "_closed", {})
    monkeypatch.setattr("server.core.ch.get_client", lambda: _Registry())
    monkeypatch.setattr("server.observability.audit.emit", _emit)
    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    monkeypatch.setattr(ep, "_output", _answered)
    request_work.begin()
    set_current_auth(_caller(Role.ORG_ADMIN))
    assert await ep.handle_extraction_policy_get(_get("namespace", "vault")) == "answered"
    assert rows == [("namespace.restricted_access", "vault", "extraction_policy.get")]
    assert await ep.handle_extraction_policy_get(_get("namespace", "team")) == "answered"
    assert len(rows) == 1  # a namespace that is not restricted leaves none


@pytest.mark.asyncio
async def test_a_classification_that_cannot_be_read_refuses_an_admitted_read(
    admin: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the read needs its audit row is unknown. Fails when the handler answers
    without the row, or when the refusal is not counted as the server's failure."""
    from server.auth.context import set_current_auth
    from server.auth.directory import ClassificationUnavailable

    class _Unread:
        async def is_restricted(self, org: str, namespace: str) -> bool:
            raise ClassificationUnavailable("the directory is down")

    monkeypatch.setattr(ep, "directory", lambda: _Unread())
    request_work.begin()
    set_current_auth(_caller(Role.ORG_ADMIN))
    with pytest.raises(AuthInsufficientError) as refused:
        await ep.handle_extraction_policy_get(_get("namespace", "team"))
    assert str(refused.value) == ep._REFUSED
    assert admin["noted"] == []
    assert fail_closed.answered_unverified() is True
    # The org's rules name no namespace: nothing to classify.
    assert await ep.handle_extraction_policy_get(_get("org")) == "answer for o/"


@pytest.mark.asyncio
async def test_with_sign_in_off_no_classification_is_read(
    admin: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No caller, so no row to write. Fails when a server with sign-in off reads the
    directory for a row it never writes, and so refuses while the directory is down."""

    def _unwired() -> Any:
        raise AssertionError("the classification was read with no caller")

    monkeypatch.setattr(ep, "directory", _unwired)
    assert await ep.handle_extraction_policy_get(_get("namespace", "team")) == "answer for o/team"
    assert admin["noted"] == []


@pytest.mark.asyncio
async def test_an_unreadable_grant_is_not_a_refusal(admin: dict[str, Any]) -> None:
    admin.update(org=False, ns=True, unreadable=True)
    read = await ep.for_caller("o", "ns")
    assert read.policy is None
    assert read.unavailable == "the caller's access could not be read"
    assert read.skipped == "the caller's access was unreadable"


@pytest.mark.asyncio
async def test_a_stale_copy_withholds_the_policy(admin: dict[str, Any]) -> None:
    admin["policy"] = customer.SwitchUnread("stale")
    read = await ep.for_caller("o", "ns")
    assert read == ep.CallerPolicy(None, "the policy could not be read", "SwitchUnread")


# ---- chaos: the grant read fails inside the real check ----


@pytest.mark.asyncio
async def test_an_unverifiable_grant_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """A writer's token on a namespace whose grant row cannot be read: the grant might
    make them its admin. Fails when the handler answers, or when the refusal is not
    counted as the server's failure."""
    from server.auth import authz
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo

    read_fails = {"value": False}

    async def _no_cap(*a: Any, **k: Any) -> None:
        return None

    async def _not_restricted(org: str, namespace: str) -> bool:
        return False

    async def _grant(org: str, namespace: str, subject: str) -> None:
        if read_fails["value"]:
            fail_closed.note_unreadable()  # what a failed grant read leaves
        return None

    async def _answered(org: str, namespace: str) -> str:
        return "answered"

    monkeypatch.setattr(authz, "claim_cap", _no_cap)
    monkeypatch.setattr(authz, "may_be_restricted", _not_restricted)
    monkeypatch.setattr(authz, "grant_role_for", _grant)
    monkeypatch.setattr(ep, "_output", _answered)
    writer = AuthInfo(
        subject="eve", org="o", namespaces=("team",), roles=(Role.WRITER,), is_service_account=False
    )

    async def _refused() -> bool:
        request_work.begin()
        set_current_auth(writer)
        with pytest.raises(AuthInsufficientError) as refused:
            await ep.handle_extraction_policy_get(_get("namespace", "team"))
        assert str(refused.value) == ep._REFUSED
        return fail_closed.answered_unverified()

    assert await _refused() is False  # no grant: the caller's refusal
    read_fails["value"] = True
    assert await _refused() is True
