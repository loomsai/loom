"""An org admin administers every standard namespace of its own org (`authz.org_reach`):
not a repository, a restricted namespace, a collection or another org's namespace, and
only on a token its principal uses itself, as platform reach asks. Only such a token, or a
platform admin's, changes who administers the org or how its people sign in
(`org_admin.own_authority`)."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, context, sharing
from server.code.domain.index import repos
from server.identity.app import namespace_classification as classification
from server.identity.app.grants import _claim_names
from server.operations.base import Role
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import principal

ORG = "example"
REPO = "code-private"
STANDARD = "team"  # no repository entry or registry row, not restricted
SECRET = "board"  # restricted


@pytest.fixture
def org(monkeypatch):
    entry = repo_config(org=ORG, namespace=REPO, repo="example/private", org_readable=False)
    entries = {(ORG, REPO): entry}
    monkeypatch.setattr(repos, "config_entry", lambda org, ns: entries.get((org, ns)))
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries.values()))
    monkeypatch.setattr(
        classification, "restricted_set", AsyncMock(return_value=frozenset({SECRET}))
    )
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=None))
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=None))


def _org_admin(**fields):
    # A dashboard session's claim names only the person's own namespaces.
    auth = principal(Role.ORG_ADMIN, org=ORG, namespaces=("personal",), service_account=False)
    return replace(auth, **fields)


def _not_own(auth, authority, monkeypatch):
    """`auth` holding org_admin as a token its principal does not use itself."""
    if authority == "scoped":
        return replace(auth, ns_roles=(("personal", "admin"),))
    if authority == "impersonated":
        monkeypatch.setattr(authz, "check_acted_for", AsyncMock())
        return replace(auth, impersonated_by="sa:gateway")
    if authority == "third-party session":
        return replace(auth, session_id="family-1")
    monkeypatch.setattr(authz, "_check_creator", AsyncMock())
    return replace(auth, creator="owner@example.com", parents=("parent-token",))


@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER, Role.ADMIN])
async def test_an_org_admin_administers_a_standard_namespace_of_its_org(org, role):
    await authz.check_authorized(_org_admin(), role, ORG, STANDARD)
    # Loom's own sign-in sessions (the dashboard, `loom login`) keep it.
    session = _org_admin(session_id="family-1", first_party=True)
    await authz.check_authorized(session, role, ORG, STANDARD)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.ADMIN])
@pytest.mark.parametrize("token_org", ["other", "*"])
async def test_an_org_admin_reaches_no_other_org(org, role, token_org):
    # An org admin of another org, and one whose token names every org, reach nothing past
    # their claim here.
    with pytest.raises(PermissionError):
        await authz.check_authorized(_org_admin(org=token_org), role, ORG, STANDARD)


@pytest.mark.parametrize("authority", ["own", "third-party session"])
async def test_an_op_naming_no_namespace_admits_an_org_admin_of_its_org(
    org, monkeypatch, authority
):
    """The org's own ops that name no namespace (its settings, accounts and policies) admit
    an org admin's token of the org, its principal's own or a third-party client's session
    (`authz.org_admin_of`), and a platform admin of any org."""
    auth = _org_admin() if authority == "own" else _not_own(_org_admin(), authority, monkeypatch)
    await authz.check_authorized(auth, Role.ORG_ADMIN, ORG)
    root = principal(Role.PLATFORM_ADMIN, org="*", service_account=False)
    await authz.check_authorized(root, Role.ORG_ADMIN, ORG)


async def test_an_op_naming_no_namespace_admits_no_org_admin_of_every_org(org):
    """An org admin administers its own org, and only a platform admin spans orgs: a token
    of `*` that holds org_admin passes none of an org's ops that name no namespace, whatever
    its claim, though a role below org_admin still admits it as any token of `*`."""
    for namespaces in (("personal",), ("*",)):
        wide = _org_admin(org="*", namespaces=namespaces)
        with pytest.raises(PermissionError, match="an org admin of org 'example' required"):
            await authz.check_authorized(wide, Role.ORG_ADMIN, ORG)
        await authz.check_authorized(wide, Role.ADMIN, ORG)


async def test_the_refusal_of_a_token_of_every_org_says_it_administers_none(org):
    """The refusal names the token's org as the reason, not the role it holds, and says
    which org's token would pass."""
    wide = _org_admin(org="*", namespaces=("*",))
    with pytest.raises(PermissionError) as named:
        await authz.check_authorized(wide, Role.ORG_ADMIN, ORG)
    assert str(named.value).startswith(
        "an org admin of org 'example' required; a token of org '*' administers no org: "
        "use a token of org 'example'"
    )
    with pytest.raises(PermissionError) as unnamed:
        await authz.check_authorized(wide, Role.ORG_ADMIN, None)
    assert str(unnamed.value).startswith(
        "a token of org '*' administers no org: use a token of the org you administer"
    )
    assert "holds the role" not in str(named.value) + str(unnamed.value)


async def test_a_refused_org_admin_op_says_how_an_org_admin_is_made(org):
    """An org's own op refused to a token without org_admin names the ways to one: the
    Users page or org.admin.add, then a sign-in or a token minted with the role. An admin
    of every namespace of the org is not its org admin."""
    for auth in (
        principal(Role.ADMIN, org=ORG, namespaces=("*",), service_account=False),
        principal(Role.WRITER, org=ORG, namespaces=("team",), service_account=False),
    ):
        with pytest.raises(PermissionError) as refused:
            await authz.check_authorized(auth, Role.ORG_ADMIN, ORG)
        said = str(refused.value)
        assert said.startswith("role ORG_ADMIN required; principal has")
        for how in ("Users → Make org admin", "org.admin.add", "--roles org_admin"):
            assert how in said


async def test_a_platform_admin_of_every_org_passes_no_org_op_on_an_org_host(org):
    """On an org host a platform admin's token counts as org admin of the host's org at
    most (`AuthInfo.wielded_roles`): one of `*` is the org admin of no org, so the host
    org's ops that name no namespace refuse it and point it to the deployment's own host,
    while a platform admin's token of the host's org passes them."""
    from server.auth import org_host

    root = principal(Role.PLATFORM_ADMIN, org="*", service_account=False)
    bound = org_host.bind(ORG)
    try:
        with pytest.raises(PermissionError) as refused:
            await authz.check_authorized(root, Role.ORG_ADMIN, ORG)
        assert str(refused.value).endswith(authz.ORG_HOST_NOTE)
        await authz.check_authorized(replace(root, org=ORG), Role.ORG_ADMIN, ORG)
    finally:
        org_host.unbind(bound)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.ADMIN])
async def test_an_org_admin_is_refused_a_restricted_namespace_in_a_writers_words(org, role):
    with pytest.raises(PermissionError) as refused:
        await authz.check_authorized(_org_admin(), role, ORG, SECRET)
    # The words a name its claim does not cover gets, as a writer of the org is refused.
    writer = replace(_org_admin(roles=(Role.WRITER,)), subject="writer@example.com")
    assert str(refused.value) == authz._unnamed_message(_org_admin(), role, ORG, SECRET)
    with pytest.raises(PermissionError) as as_writer:
        await authz.check_authorized(writer, role, ORG, SECRET)
    assert str(refused.value).replace("org_admin@", "writer@") == str(as_writer.value)
    assert "restricted" not in str(refused.value)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER, Role.ADMIN])
async def test_an_org_admin_does_not_reach_a_repository(org, role):
    with pytest.raises(PermissionError):
        await authz.check_authorized(_org_admin(), role, ORG, REPO)


@pytest.mark.parametrize("self_service", [True, False])
@pytest.mark.parametrize("role", [Role.VIEWER, Role.ADMIN])
async def test_an_org_admin_does_not_reach_a_repository_only_the_registry_holds(
    org, monkeypatch, role, self_service
):
    # A self-service repository this replica's snapshot does not hold yet: the registry is
    # read at the check, and its row is a repository with code self-service off too.
    from server.code.app.index import repo_registry
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_enabled", self_service)

    async def registered(o: str, ns: str, *, self_service_off_too: bool = False) -> bool:
        listed = settings.code_self_service_enabled or self_service_off_too
        return listed and (o, ns) == (ORG, "code-new")

    monkeypatch.setattr(repo_registry, "registered", registered)
    assert repos.config_entry(ORG, "code-new") is None
    with pytest.raises(PermissionError):
        await authz.check_authorized(_org_admin(), role, ORG, "code-new")
    await authz.check_authorized(_org_admin(), role, ORG, STANDARD)


async def test_an_unread_registry_admits_no_org_admin_read_by_reach(org, monkeypatch):
    from server.code.app.index import repo_registry
    from server.core.errors import BackendUnavailableError

    monkeypatch.setattr(repo_registry, "registered", AsyncMock(side_effect=OSError("down")))
    with pytest.raises(BackendUnavailableError):
        await authz.check_authorized(_org_admin(), Role.VIEWER, ORG, STANDARD)


async def test_an_org_admin_reaches_no_collection(org, monkeypatch):
    monkeypatch.setattr(sharing, "roles", AsyncMock(return_value={}), raising=False)
    with pytest.raises(PermissionError):
        await authz.check_authorized(_org_admin(), Role.VIEWER, ORG, "col-abcdef")


@pytest.mark.parametrize(
    "authority", ["scoped", "impersonated", "delegated", "third-party session"]
)
async def test_org_admin_reach_counts_only_on_a_token_its_principal_uses(
    org, monkeypatch, authority
):
    with pytest.raises(PermissionError):
        await authz.check_authorized(
            _not_own(_org_admin(), authority, monkeypatch), Role.ADMIN, ORG, STANDARD
        )


async def test_an_ns_write_claim_still_bounds_org_admin_writes(org):
    auth = _org_admin(write_namespaces=("personal",))
    await authz.check_authorized(auth, Role.VIEWER, ORG, STANDARD)
    with pytest.raises(PermissionError):
        await authz.check_authorized(auth, Role.WRITER, ORG, STANDARD)


def test_an_org_admin_with_reach_reads_its_org_whole_and_no_other():
    assert context.reads_every_namespace(_org_admin(), ORG)
    assert not context.reads_every_namespace(_org_admin(), "other")
    assert not context.reads_every_namespace(_org_admin(session_id="family-1"), ORG)
    assert not context.reads_every_namespace(_org_admin(roles=(Role.ADMIN,)), ORG)


def test_an_org_admin_token_of_every_org_reads_no_org_whole():
    """An org-wide rollup is an org-wide view: a token of `*` that holds org_admin is the
    org admin of no org, so it reads an org as a member does whatever its claim, where a
    token of the org with a `*` claim reads it whole though its principal does not use it
    itself."""
    for namespaces in (("personal",), ("*",)):
        assert not context.reads_every_namespace(_org_admin(org="*", namespaces=namespaces), ORG)
    session = _org_admin(namespaces=("*",), session_id="family-1")
    assert context.reads_every_namespace(session, ORG)


def test_a_platform_admin_of_every_org_reads_no_org_whole_on_an_org_host():
    """On an org host a platform admin's token counts as org admin of the host's org at
    most (`AuthInfo.wielded_roles`): one of `*` reads the org-wide rollups there as a
    member does, `*` claim and all, while one of the host's org reads them whole, as
    either does off any host."""
    from server.auth import org_host

    root = principal(Role.PLATFORM_ADMIN, org="*", namespaces=("*",), service_account=False)
    assert context.reads_every_namespace(root, ORG)
    bound = org_host.bind(ORG)
    try:
        assert not context.reads_every_namespace(root, ORG)
        assert context.reads_every_namespace(replace(root, org=ORG), ORG)
    finally:
        org_host.unbind(bound)


def test_an_org_admin_with_reach_decides_requests_on_every_namespace_with_no_admin():
    assert _claim_names(_org_admin(), ORG) is None
    assert _claim_names(_org_admin(session_id="family-1"), ORG) == ["personal"]
    assert _claim_names(_org_admin(write_namespaces=("personal",)), ORG) == ["personal"]


_STAR = principal(Role.VIEWER, org=ORG, namespaces=("*",))
_PLATFORM = principal(Role.PLATFORM_ADMIN, org=ORG, namespaces=("personal",), service_account=False)
_PAST_CLAIMS = {
    "org admin": (lambda mp: _org_admin(), True),
    "org admin's own sign-in session": (
        lambda mp: _org_admin(session_id="family-1", first_party=True),
        True,
    ),
    "platform admin": (lambda mp: _PLATFORM, True),
    "service account with a `*` claim": (lambda mp: _STAR, True),
    "`*` claim in a third-party session": (lambda mp: replace(_STAR, session_id="family-1"), True),
    "delegated `*` claim": (lambda mp: _not_own(_STAR, "delegated", mp), False),
    "named claim": (
        lambda mp: replace(_STAR, namespaces=("personal",), roles=(Role.ADMIN,)),
        False,
    ),
    "org admin of every org": (lambda mp: _org_admin(org="*"), False),
    **{
        f"org admin, {authority}": (
            lambda mp, authority=authority: _not_own(_org_admin(), authority, mp),
            False,
        )
        for authority in ("scoped", "impersonated", "delegated", "third-party session")
    },
}


@pytest.mark.parametrize("host", [False, True], ids=["deployment host", "org host"])
@pytest.mark.parametrize("who", list(_PAST_CLAIMS))
async def test_reads_past_claims_answers_as_the_gate_on_a_namespace_no_claim_names(
    org, monkeypatch, who, host
):
    """whoami's `reads_org` (`context.reads_past_claims`) is what the gate answers for a
    viewer read of a standard namespace of the token's org that its claim does not name,
    on the deployment's host and on the org's own host, where a platform admin's token of
    the org counts as its org admin."""
    from server.auth import org_host

    bound = org_host.bind(ORG) if host else None
    try:
        build, expected = _PAST_CLAIMS[who]
        auth = build(monkeypatch)
        try:
            await authz.check_authorized(auth, Role.VIEWER, ORG, STANDARD)
            admitted = True
        except PermissionError:
            admitted = False
        assert (context.reads_past_claims(auth), admitted) == (expected, expected)
    finally:
        if bound is not None:
            org_host.unbind(bound)


async def test_the_default_leaves_org_admin_reach_out(org, monkeypatch):
    from server.core import grant_cache

    monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=grant_cache.GrantMap({})))
    gate = authz.CachedGate(_org_admin(), ORG)
    assert await gate.admits(STANDARD, Role.WRITER)
    assert not await gate.admits_without_reach(STANDARD, Role.WRITER)
    assert await gate.admits_without_reach("personal", Role.WRITER)


# Each op that changes who is or becomes an org admin, or how the org's people sign in.
_OWN_AUTHORITY_OPS = {
    "org.admin.add": {"subject": "bob"},
    "org.admin.remove": {"subject": "bob"},
    "org.sso.set": {},
    "org.sso.delete": {"connection_id": "c1"},
    "org.scim.issue": {},
    "org.scim.revoke": {},
    "org.issuers.set": {"issuer": "https://idp.example.com"},
    "org.issuers.delete": {"issuer": "https://idp.example.com"},
    "org.domain.add": {"domain": "example.com"},
    "org.domain.verify": {"domain": "example.com"},
    "org.domain.remove": {"domain": "example.com"},
}


@pytest.mark.parametrize("name", sorted(_OWN_AUTHORITY_OPS))
@pytest.mark.parametrize(
    "authority", ["scoped", "impersonated", "delegated", "third-party session"]
)
async def test_who_administers_the_org_changes_only_by_its_admin_signed_in_itself(
    monkeypatch, name, authority
):
    # A token that keeps org_admin for the org's other ops makes no org admin of its next
    # sign-in: not by the org admin rows, its sign-in connection, its issuers or its domains.
    from server.core.errors import AuthInsufficientError
    from server.operations.registry import OPERATIONS_BY_NAME
    from tests.unit.principals import acting_as

    op = OPERATIONS_BY_NAME[name]
    assert op.required_role is Role.ORG_ADMIN
    body = op.input_model(org=ORG, **_OWN_AUTHORITY_OPS[name])
    with acting_as(_not_own(_org_admin(), authority, monkeypatch)):
        with pytest.raises(AuthInsufficientError, match="signed in itself"):
            await op.handler(body)


@pytest.mark.parametrize("authority", ["scoped", "third-party session"])
async def test_an_erasure_of_a_user_refuses_an_org_admin_not_signed_in_itself_saying_so(
    monkeypatch, authority
):
    from server.core.errors import AuthInsufficientError
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app.handlers import handle_erasure_request
    from tests.unit.principals import acting_as

    body = ErasureRequestInput(
        org=ORG, scope_type="user_id", scope_value="u-1", requester="human:admin"
    )
    with acting_as(_not_own(_org_admin(), authority, monkeypatch)):
        with pytest.raises(
            AuthInsufficientError, match="an org admin of org 'example' signed in itself"
        ):
            await handle_erasure_request(body)


class _Admitted(Exception):
    """Raised past erasure.request's authorization, so no saga runs."""


@pytest.fixture
def erase(org, monkeypatch):
    """erasure.request of a scope in ORG, which raises `_Admitted` once it is authorized,
    so a refusal is answered before any saga."""
    import json

    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import handlers, hold_waits
    from tests.unit.ch_fake import RecordingCH

    async def admitted(*args, **kwargs):
        raise _Admitted

    monkeypatch.setattr(hold_waits, "require_holds_rollout", admitted)
    monkeypatch.setattr(handlers, "require_session_rollout", admitted)
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=[]))
    RecordingCH(strict=False).install(monkeypatch)

    def call(scope_type, named):
        value = named
        if scope_type == "session":
            value = json.dumps({"namespace": named, "session_id": "s-1"})
        elif scope_type == "namespace_list":
            value = json.dumps(named)
        body = ErasureRequestInput(
            org=ORG, scope_type=scope_type, scope_value=value, requester="human:admin"
        )
        return handlers.handle_erasure_request(body)

    return call


async def test_an_org_admin_erases_no_namespace_an_org_wide_read_hides_from_it(erase):
    """A namespace, session or namespace-list erasure naming a restricted namespace or a
    repository its reach does not cover answers as an unknown namespace, before any saga,
    so none is left that it cannot read and the refusal says nothing of why; a standard
    namespace and a collection are erased, and a platform admin erases the restricted
    namespace."""
    from server.core.errors import NamespaceNotFoundError
    from tests.unit.principals import acting_as

    with acting_as(_org_admin()):
        refusals = [(t, ns) for t in ("namespace", "session") for ns in (SECRET, REPO)]
        refusals += [("namespace_list", [STANDARD, SECRET]), ("namespace_list", [REPO])]
        for scope_type, named in refusals:
            with pytest.raises(NamespaceNotFoundError) as refused:
                await erase(scope_type, named)
            hidden = named if isinstance(named, str) else named[-1]
            assert str(refused.value) == f"{hidden!r} is not a namespace of org {ORG!r}"
        for scope_type, named in [("namespace", STANDARD), ("namespace", "col-team")]:
            with pytest.raises(_Admitted):
                await erase(scope_type, named)
        with pytest.raises(_Admitted):
            await erase("namespace_list", [STANDARD, "col-team"])
    with acting_as(principal(Role.PLATFORM_ADMIN, org="ops", service_account=False)):
        for scope_type, named in [("namespace", SECRET), ("namespace_list", [SECRET, REPO])]:
            with pytest.raises(_Admitted):
                await erase(scope_type, named)


async def test_an_unread_restricted_set_refuses_an_org_admin_erasure_as_retryable(
    erase, monkeypatch
):
    """An unread restricted set is a 403 the caller may resend, as the gate answers an
    unread classification; a platform admin reads none of it."""
    from server.auth.directory import ClassificationUnavailable
    from server.core.errors import AuthInsufficientError
    from tests.unit.principals import acting_as

    restricted = AsyncMock(side_effect=ClassificationUnavailable("down"))
    monkeypatch.setattr(classification, "restricted_set", restricted)
    with acting_as(_org_admin()):
        for scope_type, named in [("namespace", SECRET), ("namespace_list", [STANDARD])]:
            with pytest.raises(AuthInsufficientError, match="could not tell") as refused:
                await erase(scope_type, named)
            assert refused.value.extra == {"category": "dependency", "retryable": True}
    restricted.reset_mock()
    with acting_as(principal(Role.PLATFORM_ADMIN, org="ops", service_account=False)):
        with pytest.raises(_Admitted):
            await erase("namespace_list", [SECRET, STANDARD])
    restricted.assert_not_awaited()


async def test_an_unread_grant_elsewhere_leaves_a_sure_refusal_a_404(erase, monkeypatch):
    """Only the names sent are read, and a name refused for sure (a restricted one, or a
    repository hidden by reach) is a 404 whatever else could not be read, before it or
    after it. An unread grant alone is the retryable 403 an unread restricted set gives,
    which names no classification."""
    from server.core.errors import AuthInsufficientError, NamespaceNotFoundError
    from tests.unit.principals import acting_as

    restricted = AsyncMock(return_value=frozenset({SECRET, "vault"}))
    monkeypatch.setattr(classification, "restricted_set", restricted)

    async def verdict(auth, role, org, namespace, **_):
        return None if namespace == "vault" else False

    monkeypatch.setattr(authz, "restricted_verdict", verdict)
    with acting_as(_org_admin()):
        for named in ([SECRET, "vault"], ["vault", SECRET], [REPO, "vault"], ["vault", REPO]):
            with pytest.raises(NamespaceNotFoundError):
                await erase("namespace_list", named)
        with pytest.raises(AuthInsufficientError, match="could not tell") as unread:
            await erase("namespace_list", ["vault", STANDARD])
        assert unread.value.extra == {"category": "dependency", "retryable": True}
        assert "restricted" not in str(unread.value)


async def test_a_star_claim_naming_a_repository_whose_grant_is_gone_erases_none_of_it(
    erase, monkeypatch
):
    """A `*` claim reads every repository but one it also names, which the gate caps at
    the subject's live grant there (`authz.claim_cap`): with that grant gone, the org
    admin's erasure naming it answers as an unknown namespace, a sure refusal. The same
    claim without the name erases it."""
    from server.core import grant_cache
    from server.core.errors import NamespaceNotFoundError
    from tests.unit.principals import acting_as

    capped = AsyncMock(return_value=grant_cache.GrantMap({REPO: 0}))
    monkeypatch.setattr(grant_cache, "grant_map", capped)
    with acting_as(_org_admin(namespaces=("*", REPO))):
        for scope_type, named in [("namespace", REPO), ("namespace_list", [STANDARD, REPO])]:
            with pytest.raises(NamespaceNotFoundError):
                await erase(scope_type, named)
    with acting_as(_org_admin(namespaces=("*",))):
        with pytest.raises(_Admitted):
            await erase("namespace_list", [STANDARD, REPO])


async def test_an_unread_grant_map_leaves_a_sure_refusal_after_it_a_404(erase, monkeypatch):
    """A repository whose grant map could not be read answers the gate's 503 alone, and a
    name refused for sure after it is still a 404."""
    from server.core import grant_cache
    from server.core.errors import BackendUnavailableError, NamespaceNotFoundError
    from tests.unit.principals import acting_as

    unread = AsyncMock(side_effect=BackendUnavailableError("grants could not be read"))
    monkeypatch.setattr(grant_cache, "grant_map", unread)
    with acting_as(_org_admin()):
        with pytest.raises(NamespaceNotFoundError):
            await erase("namespace_list", [REPO, SECRET])
        with pytest.raises(BackendUnavailableError, match="grants"):
            await erase("namespace_list", [REPO, STANDARD])
    unread.assert_awaited()


async def test_a_refused_session_erasure_names_its_namespace(erase):
    """A session erasure refused for want of admin names the namespace, quoted, not the
    scope's JSON."""
    from server.core.errors import AuthInsufficientError
    from tests.unit.principals import acting_as

    member = principal(Role.WRITER, org=ORG, namespaces=("personal",), service_account=False)
    with acting_as(member), pytest.raises(AuthInsufficientError) as refused:
        await erase("session", STANDARD)
    assert f"admin on the target {STANDARD!r}, " in str(refused.value)


async def test_an_unread_registry_refuses_an_org_admin_erasure_with_a_503(erase, monkeypatch):
    """An unread repository registry is a 503 for every scope: the namespace scope's admin
    check meets it in the gate, a namespace list's in the names it reads."""
    from server.code.app.index import repo_registry
    from server.core.errors import BackendUnavailableError
    from tests.unit.principals import acting_as

    unread = AsyncMock(side_effect=OSError("down"))
    monkeypatch.setattr(repo_registry, "registered", unread)
    monkeypatch.setattr(repo_registry, "registered_namespaces", unread)
    with acting_as(_org_admin()):
        for scope_type, named in [
            ("namespace", STANDARD),
            ("namespace_list", [STANDARD]),
            ("namespace_list", [STANDARD, "other"]),
        ]:
            with pytest.raises(BackendUnavailableError, match="registry"):
                await erase(scope_type, named)


async def test_an_export_that_cannot_tell_what_to_leave_out_is_refused_as_retryable(
    org, monkeypatch
):
    """An unread restricted set or registry refuses an org admin's export of a user with a
    403 the caller may resend, as the gate answers an unread classification."""
    from server.core.errors import AuthInsufficientError
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers
    from tests.unit.principals import acting_as

    monkeypatch.setattr(context, "org_wide_read_hidden", AsyncMock(return_value=["*"]))
    body = ErasureExportInput(org=ORG, scope_type="user_id", scope_value="u1", requester="ops")
    with acting_as(_org_admin()), pytest.raises(AuthInsufficientError) as refused:
        await handlers.handle_erasure_export(body)
    assert refused.value.extra == {"category": "dependency", "retryable": True}


async def test_an_admin_of_a_restricted_namespace_erases_it(erase, monkeypatch):
    """An org admin that holds the restricted namespace's grant and names it in its claim
    is that namespace's admin, and erases it."""
    from tests.unit.principals import acting_as

    async def granted(org, namespace, subject):
        return Role.ADMIN if namespace == SECRET else None

    monkeypatch.setattr(authz, "grant_role_for", granted)
    monkeypatch.setattr(authz, "_lookup_grant", granted)
    with acting_as(_org_admin(namespaces=("personal", SECRET))):
        with pytest.raises(_Admitted):
            await erase("namespace", SECRET)


def test_an_org_admin_signed_in_itself_or_a_platform_admin_has_the_authority():
    from server.core.errors import AuthInsufficientError
    from server.identity.app.org_admin import own_authority
    from tests.unit.principals import acting_as

    for auth in (_org_admin(), _org_admin(session_id="family-1", first_party=True)):
        with acting_as(auth):
            own_authority(ORG)
    with acting_as(principal(Role.PLATFORM_ADMIN, org="ops", service_account=False)):
        own_authority(ORG)
    for auth in (_org_admin(org="other"), _org_admin(org="*"), _org_admin(roles=(Role.ADMIN,))):
        with acting_as(auth), pytest.raises(AuthInsufficientError):
            own_authority(ORG)


async def test_ops_health_reads_a_namespace_only_where_the_gate_admits_the_caller(org, monkeypatch):
    """`ops.health` with a `namespace` reads that namespace's counts, so the gate decides
    it: an org admin signed in itself is refused a restricted namespace and a repository,
    and its third-party client's session every namespace past its claim, before any read."""
    from server.core.errors import AuthInsufficientError
    from server.insights.api.models_ops import OpsHealthInput
    from server.insights.app import ops
    from tests.unit.principals import acting_as

    def no_client():
        raise AssertionError("the health checks read ClickHouse")

    monkeypatch.setattr("server.core.ch.get_client", no_client)
    refusals = [(_org_admin(), SECRET), (_org_admin(), REPO)]
    refusals.append((_org_admin(session_id="client-session"), STANDARD))
    for auth, namespace in refusals:
        with acting_as(auth), pytest.raises(AuthInsufficientError):
            await ops.handle_ops_health(OpsHealthInput(org=ORG, namespace=namespace))
    # Its own reach admits the standard namespace: the checks go on to read.
    with acting_as(_org_admin()), pytest.raises(AssertionError, match="checks read"):
        await ops.handle_ops_health(OpsHealthInput(org=ORG, namespace=STANDARD))


async def test_ops_health_counts_the_org_only_for_a_caller_that_reads_it_whole(org, monkeypatch):
    """With no namespace the counts are the org's, and a caller that reads part of it could
    subtract the namespaces it reads to get a hidden one's. An org admin a restricted
    namespace and a repository are hidden from, and its third-party client's session, get
    each count as not counted and send no count read; a caller that reads the org whole
    gets the counts."""
    from server.insights.api.models_ops import OpsHealthInput
    from server.insights.app import op_mix, ops
    from server.insights.store import ops as ops_store
    from server.memory.app import procedure_plane_health
    from tests.unit.ch_fake import RecordingCH
    from tests.unit.principals import acting_as

    names = ["embedding_stubs", "op_mix", "procedure_plane"]
    counted: list[str] = []

    def count(name):
        async def read(*args, **kwargs):
            counted.append(name)
            raise OSError("no count here")

        return read

    monkeypatch.setattr(ops_store, "embedding_stub_count", count("embedding_stubs"))
    monkeypatch.setattr(op_mix, "op_mix", count("op_mix"))
    monkeypatch.setattr(procedure_plane_health, "procedure_plane", count("procedure_plane"))
    RecordingCH(strict=False).install(monkeypatch)
    for auth in (_org_admin(), _org_admin(session_id="client-session")):
        with acting_as(auth):
            out = await ops.handle_ops_health(OpsHealthInput(org=ORG))
        shown = {c.name: (c.status, c.data) for c in out.checks if c.name in names}
        assert shown == {name: ("warn", {"read": "not_permitted"}) for name in names}
    assert counted == []
    monkeypatch.setattr(classification, "restricted_set", AsyncMock(return_value=frozenset()))
    with acting_as(principal(Role.PLATFORM_ADMIN, org="ops", service_account=False)):
        await ops.handle_ops_health(OpsHealthInput(org=ORG))
    assert counted == names
