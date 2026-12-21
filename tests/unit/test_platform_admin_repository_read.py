"""Platform authority reads registered repositories and reaches every standard
namespace of every org, without widening other scopes."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.auth import authz
from server.auth.directory import ClassificationUnavailable
from server.code.app.index import repo_registry
from server.code.domain.index import repos
from server.core import grant_cache
from server.identity.app import namespace_classification as classification
from server.identity.app import namespace_kinds
from server.operations.base import Role, grant_rank
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

ORG = "example"
NS = "code-private"
STANDARD = "team"  # a namespace with no repository entry or registry row, not restricted


@pytest.fixture
def repository(monkeypatch):
    entries = {
        (ORG, NS): repo_config(
            org=ORG,
            namespace=NS,
            repo="example/private",
            classification="restricted",
            org_readable=False,
        )
    }
    monkeypatch.setattr(repos, "config_entry", lambda org, ns: entries.get((org, ns)))
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries.values()))
    monkeypatch.setattr(classification, "restricted_set", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=None))
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=None))
    return entries


def _admin(**fields):
    # A dashboard session's claim names only the person's own namespaces.
    return principal(
        Role.PLATFORM_ADMIN, org=ORG, namespaces=("personal",), service_account=False, **fields
    )


def _not_own(auth, authority, monkeypatch):
    """`auth` holding platform_admin as a scoped, impersonated or delegated token."""
    if authority == "scoped":
        return replace(auth, ns_roles=(("personal", "viewer"),))
    if authority == "impersonated":
        return replace(auth, impersonated_by="sa:gateway")
    monkeypatch.setattr(authz, "_check_creator", AsyncMock())
    return replace(auth, creator="owner@example.com", parents=("parent-token",))


@pytest.mark.parametrize("level", ["standard", "restricted"])
@pytest.mark.parametrize("cross_org", [False, True])
async def test_platform_admin_reads_repository_without_claim_or_grant(repository, level, cross_org):
    repository[(ORG, NS)] = replace(repository[(ORG, NS)], classification=level)
    auth = _admin()
    if cross_org:
        auth = replace(auth, org="other")
    await authz.check_authorized(auth, Role.VIEWER, ORG, NS)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER, Role.ADMIN])
@pytest.mark.parametrize("cross_org", [False, True])
async def test_platform_admin_reaches_a_standard_namespace_without_claim_or_grant(
    repository, role, cross_org
):
    auth = _admin()
    if cross_org:
        auth = replace(auth, org="other")
    await authz.check_authorized(auth, role, ORG, STANDARD)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER])
@pytest.mark.parametrize("org", ["*", "-"])
async def test_platform_authority_covers_nothing_in_an_org_that_names_no_tenant(
    repository, role, org
):
    with pytest.raises(PermissionError):
        await authz.check_authorized(_admin(), role, org, STANDARD)


@pytest.mark.parametrize("authority", ["scoped", "impersonated", "delegated"])
async def test_platform_role_reaches_no_standard_namespace_through_token_authority(
    repository, monkeypatch, authority
):
    # The acted-for subject is checked elsewhere; this refusal is the gate's own.
    monkeypatch.setattr(authz, "check_acted_for", AsyncMock())
    with pytest.raises(PermissionError):
        await authz.check_authorized(
            _not_own(_admin(), authority, monkeypatch), Role.ADMIN, ORG, STANDARD
        )


@pytest.mark.parametrize("live", ["viewer", None])  # a viewer grant, a revoked one
async def test_no_grant_caps_platform_authority_as_none_caps_a_wildcard(
    repository, monkeypatch, live
):
    ranks = {STANDARD: grant_rank(live) if live else 0}
    monkeypatch.setattr(
        grant_cache, "grant_map", AsyncMock(return_value=grant_cache.GrantMap(ranks))
    )
    member = replace(_admin(), namespaces=("personal", STANDARD))
    await authz.check_authorized(member, Role.ADMIN, ORG, STANDARD)
    # The same claim under a namespace admin's own role is capped at the grant.
    with pytest.raises(PermissionError, match="no further than the grant"):
        await authz.check_authorized(
            replace(member, roles=(Role.ADMIN,)), Role.ADMIN, ORG, STANDARD
        )


async def test_a_scoped_platform_token_stays_capped_at_its_grant(repository, monkeypatch):
    monkeypatch.setattr(
        grant_cache, "grant_map", AsyncMock(return_value=grant_cache.GrantMap({STANDARD: 0}))
    )
    scoped = replace(_admin(), namespaces=(STANDARD,), ns_roles=((STANDARD, "admin"),))
    with pytest.raises(PermissionError, match="no further than the grant"):
        await authz.check_authorized(scoped, Role.VIEWER, ORG, STANDARD)


async def test_platform_authority_writes_no_repository_the_snapshot_does_not_hold(
    repository, monkeypatch
):
    # A self-service repository another replica added: its registry row is active though
    # this process's snapshot does not hold it yet. Platform authority reads it either
    # way, so a read reads no row.
    row = AsyncMock(return_value=True)
    monkeypatch.setattr(repo_registry, "registered", row)
    await authz.check_authorized(_admin(), Role.VIEWER, ORG, "code-new")
    row.assert_not_awaited()
    for role in (Role.WRITER, Role.ADMIN):
        with pytest.raises(PermissionError):
            await authz.check_authorized(_admin(), role, ORG, "code-new")
    row.assert_awaited_with(ORG, "code-new", self_service_off_too=False)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER, Role.ADMIN])
async def test_a_code_kind_row_alone_makes_no_repository(repository, monkeypatch, role):
    # `namespace.register` takes a namespace's kind from its caller.
    monkeypatch.setattr(namespace_kinds, "kind_map", AsyncMock(return_value={STANDARD: "code"}))
    await authz.check_authorized(_admin(), role, ORG, STANDARD)


async def test_an_unreadable_registry_covers_no_write_and_answers_a_retry(repository, monkeypatch):
    """Reads need no registry read. A write only platform authority could admit is a
    503 to retry, never a refusal a default pick or a listing would pass over; a grant
    that admits the write still does."""
    from server.core.errors import BackendUnavailableError

    monkeypatch.setattr(repo_registry, "registered", AsyncMock(side_effect=OSError("down")))
    await authz.check_authorized(_admin(), Role.VIEWER, ORG, STANDARD)
    with pytest.raises(BackendUnavailableError):
        await authz.check_authorized(_admin(), Role.ADMIN, ORG, STANDARD)
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=Role.ADMIN))
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=Role.ADMIN))
    await authz.check_authorized(_admin(), Role.ADMIN, ORG, STANDARD)


async def test_a_write_the_claim_covers_reads_no_registry(repository, monkeypatch):
    row = AsyncMock(return_value=False)
    monkeypatch.setattr(repo_registry, "registered", row)
    await authz.check_authorized(_admin(), Role.ADMIN, ORG, "personal")
    row.assert_not_awaited()


async def test_a_write_a_known_grant_admits_reads_no_registry(repository, monkeypatch):
    """A listing or default (`CachedGate`) hands the grant in: one that admits the write
    leaves platform authority unasked, and one that does not still asks it."""
    row = AsyncMock(return_value=False)
    monkeypatch.setattr(repo_registry, "registered", row)
    await authz.check_authorized(_admin(), Role.WRITER, ORG, STANDARD, known_grant=Role.WRITER)
    row.assert_not_awaited()
    await authz.check_authorized(_admin(), Role.WRITER, ORG, STANDARD, known_grant=Role.VIEWER)
    row.assert_awaited_once_with(ORG, STANDARD, self_service_off_too=False)


@pytest.mark.registry_rows
@pytest.mark.parametrize(
    ("row", "registered"),
    [
        ({"active": True, "row_kind": "page"}, True),
        ({"active": True, "row_kind": ""}, True),
        ({"active": True, "row_kind": "access"}, False),
        ({"active": False, "row_kind": "page"}, False),
        (None, False),
    ],
)
async def test_the_registry_read_counts_only_an_active_row(monkeypatch, row, registered):
    from server.settings import settings

    reads = []

    class _CH:
        async def query_one(self, sql, params=None):
            reads.append((sql, params))
            return row

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    assert await repo_registry.registered(ORG, STANDARD) is registered
    [(sql, params)] = reads
    assert "loom.code_repos" in sql and "LIMIT 1" in sql
    assert params == {"org": ORG, "ns": STANDARD}
    # With self-service off the snapshot reads no registry, and neither does this.
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    assert await repo_registry.registered(ORG, STANDARD) is False
    assert len(reads) == 1


async def test_an_entry_is_a_repository_with_no_read_and_an_unread_registry_is_unavailable(
    repository, monkeypatch
):
    from server.identity.app.directory import IdentityDirectory

    row = AsyncMock(side_effect=OSError("down"))
    monkeypatch.setattr(repo_registry, "registered", row)
    assert await IdentityDirectory().is_repository(ORG, NS) is True
    row.assert_not_awaited()
    with pytest.raises(ClassificationUnavailable):
        await IdentityDirectory().is_repository(ORG, STANDARD)


async def test_an_ns_write_claim_still_bounds_platform_writes(repository):
    auth = _admin(write_namespaces=("personal",))
    await authz.check_authorized(auth, Role.VIEWER, ORG, STANDARD)
    with pytest.raises(PermissionError):
        await authz.check_authorized(auth, Role.WRITER, ORG, STANDARD)


async def test_no_grant_caps_platform_writes_inside_the_ns_write_claim(repository, monkeypatch):
    monkeypatch.setattr(
        grant_cache,
        "grant_map",
        AsyncMock(return_value=grant_cache.GrantMap({STANDARD: grant_rank("viewer")})),
    )
    auth = replace(_admin(write_namespaces=(STANDARD,)), namespaces=("personal", STANDARD))
    await authz.check_authorized(auth, Role.WRITER, ORG, STANDARD)
    with pytest.raises(PermissionError):
        await authz.check_authorized(auth, Role.WRITER, ORG, "elsewhere")


@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER, Role.ADMIN])
@pytest.mark.parametrize("cross_org", [False, True])
async def test_a_third_party_clients_session_gets_no_platform_reach(repository, role, cross_org):
    """A third-party MCP client's sign-in session (`first_party` false) keeps its claim
    and grants; Loom's own sessions (the dashboard, `loom login`) keep platform reach."""
    session = replace(_admin(), session_id="family-1", org="other" if cross_org else ORG)
    with pytest.raises(PermissionError):
        await authz.check_authorized(session, role, ORG, STANDARD)
    await authz.check_authorized(replace(session, first_party=True), role, ORG, STANDARD)


@pytest.mark.parametrize("role", [Role.ADMIN, Role.ORG_ADMIN])
@pytest.mark.parametrize("level", ["standard", "restricted"])
async def test_namespace_and_org_admin_still_need_repository_access(repository, role, level):
    repository[(ORG, NS)] = replace(repository[(ORG, NS)], classification=level)
    auth = replace(_admin(), roles=(role,))
    with pytest.raises(PermissionError):
        await authz.check_authorized(auth, Role.VIEWER, ORG, NS)


@pytest.mark.parametrize("level", ["standard", "restricted"])
@pytest.mark.parametrize("authority", ["scoped", "impersonated", "delegated"])
async def test_platform_role_does_not_escape_token_authority(
    repository, monkeypatch, level, authority
):
    repository[(ORG, NS)] = replace(repository[(ORG, NS)], classification=level)
    with pytest.raises(PermissionError):
        await authz.check_authorized(
            _not_own(_admin(), authority, monkeypatch), Role.VIEWER, ORG, NS
        )


@pytest.mark.parametrize("role", [Role.VIEWER, Role.ADMIN])
@pytest.mark.parametrize("namespace", ["memory-private", "tracker-private", "code-unknown"])
async def test_platform_authority_does_not_open_restricted_namespaces(
    repository, monkeypatch, namespace, role
):
    monkeypatch.setattr(
        classification, "restricted_set", AsyncMock(return_value=frozenset({namespace}))
    )
    with pytest.raises(PermissionError):
        await authz.check_authorized(_admin(), role, ORG, namespace)


@pytest.mark.parametrize("role", [Role.WRITER, Role.ADMIN])
@pytest.mark.parametrize("level", ["standard", "restricted"])
@pytest.mark.parametrize("cross_org", [False, True])
async def test_repository_writes_still_require_access(repository, role, level, cross_org):
    repository[(ORG, NS)] = replace(repository[(ORG, NS)], classification=level)
    auth = replace(_admin(), org="other") if cross_org else _admin()
    with pytest.raises(PermissionError):
        await authz.check_authorized(auth, role, ORG, NS)


async def test_registered_repository_does_not_need_a_code_prefix(repository):
    cfg = repository.pop((ORG, NS))
    repository[(ORG, "repository-index")] = replace(cfg, namespace="repository-index")
    await authz.check_authorized(_admin(), Role.VIEWER, ORG, "repository-index")


async def test_new_registry_entry_is_checked_on_each_read(repository, monkeypatch):
    # Restricted, so only the entry admits: a standard name is one platform authority reaches.
    monkeypatch.setattr(
        classification, "restricted_set", AsyncMock(return_value=frozenset({"code-added"}))
    )
    with pytest.raises(PermissionError):
        await authz.check_authorized(_admin(), Role.VIEWER, ORG, "code-added")
    repository[(ORG, "code-added")] = replace(repository[(ORG, NS)], namespace="code-added")
    await authz.check_authorized(_admin(), Role.VIEWER, ORG, "code-added")
    del repository[(ORG, "code-added")]
    with pytest.raises(PermissionError):
        await authz.check_authorized(_admin(), Role.VIEWER, ORG, "code-added")


async def test_restricted_kill_switch_still_refuses_platform_admin(repository, monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "restricted_serve", False)
    with pytest.raises(PermissionError):
        await authz.check_authorized(_admin(), Role.VIEWER, ORG, NS)


async def test_unavailable_classification_still_refuses_platform_admin(repository, monkeypatch):
    monkeypatch.setattr(
        authz.directory(), "is_restricted", AsyncMock(side_effect=ClassificationUnavailable())
    )
    with pytest.raises(PermissionError):
        await authz.check_authorized(_admin(), Role.VIEWER, ORG, NS)


@pytest.mark.parametrize(("namespace", "role"), [(NS, Role.VIEWER), (STANDARD, Role.ADMIN)])
async def test_held_org_refusal_precedes_platform_authority(
    repository, monkeypatch, namespace, role
):
    from server.auth import tenancy

    monkeypatch.setattr(tenancy, "ensure_held", AsyncMock(side_effect=PermissionError("not held")))
    with pytest.raises(PermissionError, match="not held"):
        await authz.check_authorized(_admin(), role, ORG, namespace)


async def test_invalid_principal_is_refused_before_repository_authority(repository):
    with pytest.raises(PermissionError, match="invalid auth principal"):
        await authz.check_authorized(
            SimpleNamespace(roles=(Role.PLATFORM_ADMIN,)), Role.VIEWER, ORG, NS
        )


async def test_row_scope_agrees_without_revealing_foreign_memory(repository, monkeypatch):
    monkeypatch.setattr(
        classification, "restricted_set", AsyncMock(return_value=frozenset({"memory-private"}))
    )
    with acting_as(_admin()):
        assert await authz.row_in_scope(ORG, NS)
        assert not await authz.row_in_scope(ORG, "memory-private")
        assert not await authz.row_in_scope(ORG, NS, Role.WRITER)
    with acting_as(replace(_admin(), ns_roles=(("personal", "viewer"),))):
        assert not await authz.row_in_scope(ORG, NS)


@pytest.mark.parametrize("join_policy", ["open", "approval", "closed"])
@pytest.mark.parametrize("level", ["standard", "restricted"])
async def test_admin_listing_returns_actual_heads_and_counts(
    repository, monkeypatch, join_policy, level
):
    from server.code.api.models_repos import CodeReposInput
    from server.code.app import repos as listing
    from server.code.app.index import repo_registry

    repository[(ORG, NS)] = replace(repository[(ORG, NS)], classification=level)
    monkeypatch.setattr(repo_registry, "refresh_db_repos", AsyncMock(return_value=[]))
    monkeypatch.setattr(listing.CodeRepo, "all_state_many", AsyncMock(return_value={}))
    monkeypatch.setattr(
        listing,
        "_repo_directory_state",
        AsyncMock(
            return_value=listing._DirectoryState(
                {(ORG, NS): join_policy}, {(ORG, NS): "code"}, {}, {}, set()
            )
        ),
    )
    monkeypatch.setattr(listing, "_bound_trackers", AsyncMock(return_value=lambda *a: []))
    status = SimpleNamespace(
        org=ORG,
        namespace=NS,
        repo="example/private",
        branch="main",
        git_head="actual-index-head",
        clone_head="actual-clone-head",
        clone_fetched_at="2026-01-01T00:00:00Z",
        fast_tier_lag=2,
        scip_lag=3,
        scip_py_lag=4,
        tier_health=[],
        state={},
        last_refresh_at="2026-01-01T00:00:00Z",
        counts={"files": 17, "symbols": 23},
        chunks_total=10,
        chunks_embedded=10,
        embedding_coverage=1.0,
    )
    status_read = AsyncMock(return_value=status)
    monkeypatch.setattr(listing, "_repo_status_cached", status_read)
    with acting_as(replace(_admin(), org="other")):
        rows = await listing._code_repo_rows(CodeReposInput(org="other"), None)
    assert len(rows) == 1
    row = rows[0]
    assert row.readable and row.join_policy == join_policy
    assert row.git_head == status.git_head and row.clone_head == status.clone_head
    assert row.counts == status.counts and row.last_refresh_at == status.last_refresh_at
    assert row.chunks_total == 10 and row.scip_lag == 3
    assert row.my_role == ""  # read authority does not invent a maintainer grant
    assert status_read.await_count >= 1


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("role", [Role.VIEWER, Role.ADMIN])
async def test_platform_authority_never_opens_mirrors(repository, registered, role):
    mirror = "acl-0123456789abcdef01234567"
    if registered:
        repository[(ORG, mirror)] = replace(repository[(ORG, NS)], namespace=mirror)
    for auth in (_admin(), None):
        with pytest.raises(PermissionError):
            await authz.check_authorized(auth, role, ORG, mirror)


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("role", [Role.VIEWER, Role.ADMIN])
async def test_collection_gate_precedes_platform_authority(
    repository, monkeypatch, registered, role
):
    from server.auth import sharing

    namespace = sharing.COLLECTION_PREFIX + "private"
    if registered:
        repository[(ORG, namespace)] = replace(repository[(ORG, NS)], namespace=namespace)
    denied = AsyncMock(side_effect=PermissionError("collection refused"))
    monkeypatch.setattr(sharing, "check", denied)
    with pytest.raises(PermissionError, match="collection refused"):
        await authz.check_authorized(_admin(), role, ORG, namespace)
    denied.assert_awaited_once()


async def test_direct_restricted_predicate_checks_tenancy(repository, monkeypatch):
    from server.auth import tenancy

    assert await authz.restricted_allows(_admin(), Role.VIEWER, ORG, NS)
    monkeypatch.setattr(tenancy, "ensure_held", AsyncMock(side_effect=PermissionError("not held")))
    assert not await authz.restricted_allows(_admin(), Role.VIEWER, ORG, NS)


@pytest.fixture
def transports(repository, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.auth import bearer
    from server.auth.jwt import TokenError
    from server.code.app import files
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.settings import settings
    from server.transport import http, mcp_call, mcp_outcome

    tokens = {
        "admin": _admin(),
        "other-org-admin": replace(_admin(), org="other"),
        "namespace-admin": replace(_admin(), roles=(Role.ADMIN,)),
        "scoped": replace(_admin(), ns_roles=(("personal", "viewer"),)),
    }

    def verify(token):
        if token not in tokens:
            raise TokenError("revoked or unverifiable token")
        return tokens[token]

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(bearer, "authenticate_token", AsyncMock(side_effect=verify))
    monkeypatch.setattr(
        "server.auth.personal_namespace.ensure_personal_namespace_cached", AsyncMock()
    )
    monkeypatch.setattr(
        "server.identity.app.namespace_autoregister.maybe_autoregister", AsyncMock()
    )
    audit = AsyncMock()
    monkeypatch.setattr("server.identity.app.restricted_access.note_restricted_access", audit)
    monkeypatch.setattr(files, "require_code_intel", lambda: None)
    monkeypatch.setattr(files, "_not_covered_output", lambda *a: None)
    monkeypatch.setattr(files, "schedule_code_trace", lambda **kw: None)
    monkeypatch.setattr(files, "index_as_of", AsyncMock(return_value={"commit": "indexed-head"}))
    read = AsyncMock(return_value=([{"path": "src/private.py", "lang": "python"}], 1))
    monkeypatch.setattr(files.CodeRepo, "list_files", read)
    op = OPERATIONS_BY_NAME["code.files"]
    written = []

    async def _write(inp):
        written.append((inp.org, inp.namespace))
        return write.output_model(version=1)

    write = replace(OPERATIONS_BY_NAME["memory.set"], handler=_write)
    monkeypatch.setattr(http, "ALL_OPERATIONS", [op, write])
    monkeypatch.setattr(http, "_emit_event", lambda *a, **kw: None)
    monkeypatch.setattr(mcp_call, "_caller_defaults", AsyncMock(return_value=None))
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, "loom_code_files", op)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, "loom_memory_set", write)
    for mod in (mcp_call, mcp_outcome):
        monkeypatch.setattr(mod, "_emit_mcp_event", lambda *a, **kw: None)
    app = FastAPI()
    app.include_router(http.build_router())
    with TestClient(app) as client:
        yield SimpleNamespace(
            http=client, tokens=tokens, read=read, audit=audit, mcp=mcp_call, written=written
        )


# A session's claim names only its own namespaces; another org's standard one is reached
# through platform authority, which a scoped token holding the role does not have.
_FOREIGN_WRITE = {"org": "other", "namespace": STANDARD, "agent": "a", "memory_key": "k"}


@pytest.mark.parametrize("who", ["admin", "scoped"])
def test_http_platform_authority_writes_another_orgs_standard_namespace(transports, who):
    response = transports.http.post(
        "/v1/memory.set",
        json={**_FOREIGN_WRITE, "value": "v"},
        headers={"Authorization": "Bearer " + who},
    )
    if who == "admin":
        assert response.status_code == 200, response.text
        assert transports.written == [("other", STANDARD)]
    else:
        assert response.status_code == 403, response.text
        assert transports.written == []


@pytest.mark.parametrize("who", ["admin", "scoped"])
async def test_mcp_platform_authority_writes_another_orgs_standard_namespace(
    transports, monkeypatch, who
):
    defaults = {"org": ORG, "namespace": "personal", "agent": "a"}
    monkeypatch.setattr(transports.mcp, "_caller_defaults", AsyncMock(return_value=defaults))
    response = await transports.mcp._call_tool(
        1,
        {"name": "loom_memory_set", "arguments": {**_FOREIGN_WRITE, "value": "v"}},
        auth=transports.tokens[who],
    )
    result = response["result"]
    if who == "admin":
        assert not result["isError"], result
        assert transports.written == [("other", STANDARD)]
    else:
        assert result["isError"], result
        assert transports.written == []


@pytest.mark.parametrize(
    "who", ["admin", "other-org-admin", "namespace-admin", "scoped", "revoked"]
)
def test_http_repository_read_uses_actual_authorization(transports, who):
    response = transports.http.post(
        "/v1/code.files",
        json={"org": ORG, "namespace": NS, "path_prefix": "src/"},
        headers={"Authorization": "Bearer " + who},
    )
    if who in ("admin", "other-org-admin"):
        assert response.status_code == 200, response.text
        assert response.json()["files"] == [{"path": "src/private.py", "lang": "python"}]
        transports.read.assert_awaited_once()
        transports.audit.assert_awaited_once()
    else:
        assert response.status_code in (401, 403), response.text
        assert "src/private.py" not in response.text
        transports.read.assert_not_awaited()
        transports.audit.assert_not_awaited()


@pytest.mark.parametrize("who", ["admin", "other-org-admin", "namespace-admin", "scoped"])
async def test_mcp_repository_read_uses_actual_authorization(transports, who):
    response = await transports.mcp._call_tool(
        1,
        {
            "name": "loom_code_files",
            "arguments": {"org": ORG, "namespace": NS, "path_prefix": "src/"},
        },
        auth=transports.tokens[who],
    )
    result = response["result"]
    if who in ("admin", "other-org-admin"):
        assert not result["isError"], result
        assert result["structuredContent"]["files"] == [
            {"path": "src/private.py", "lang": "python"}
        ]
        transports.read.assert_awaited_once()
        transports.audit.assert_awaited_once()
    else:
        assert result["isError"], result
        assert "src/private.py" not in str(result)
        transports.read.assert_not_awaited()
        transports.audit.assert_not_awaited()


async def test_self_service_registry_snapshot_decides_repository_authority(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_configured_from_env", lambda _config, _errors: [])
    for name in ("_registry_repos", "_registry_namespaces", "_page_namespaces", "_registry_loaded"):
        monkeypatch.setattr(repos, name, getattr(repos, name))
    # Restricted, so only the entry admits: a standard name is one platform authority reaches.
    monkeypatch.setattr(
        classification, "restricted_set", AsyncMock(return_value=frozenset({"page-index"}))
    )
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=None))
    entry = repo_config(
        org=ORG,
        namespace="page-index",
        repo="example/page",
        classification="restricted",
        source="registry",
        row_kind="page",
        org_readable=False,
    )
    repos.set_registry_repos([], frozenset())
    with pytest.raises(PermissionError):
        await authz.check_authorized(_admin(), Role.VIEWER, ORG, entry.namespace)
    repos.set_registry_repos([entry], frozenset({(ORG, entry.namespace)}))
    await authz.check_authorized(_admin(), Role.VIEWER, ORG, entry.namespace)
    repos.set_registry_repos([], frozenset({(ORG, entry.namespace)}))
    with pytest.raises(PermissionError):
        await authz.check_authorized(_admin(), Role.VIEWER, ORG, entry.namespace)


@pytest.mark.parametrize("level", ["standard", "restricted"])
async def test_read_authority_does_not_admit_repository_refresh(repository, level):
    from server.code.app.member_writes import authorize_op
    from server.operations.registry import OPERATIONS_BY_NAME

    repository[(ORG, NS)] = replace(repository[(ORG, NS)], classification=level)
    with pytest.raises(PermissionError):
        await authorize_op(_admin(), OPERATIONS_BY_NAME["code.refresh"], org=ORG, namespace=NS)


@pytest.mark.parametrize("transport", ["http", "mcp"])
async def test_transport_restricted_kill_switch_precedes_repository_read(
    transports, monkeypatch, transport
):
    from server.settings import settings

    monkeypatch.setattr(settings, "restricted_serve", False)
    body = {"org": ORG, "namespace": NS, "path_prefix": "src/"}
    if transport == "http":
        response = transports.http.post(
            "/v1/code.files", json=body, headers={"Authorization": "Bearer admin"}
        )
        assert response.status_code == 403, response.text
    else:
        response = await transports.mcp._call_tool(
            1, {"name": "loom_code_files", "arguments": body}, auth=transports.tokens["admin"]
        )
        assert response["result"]["isError"], response
    transports.read.assert_not_awaited()
    transports.audit.assert_not_awaited()


@pytest.mark.parametrize("op_name", ["memory.set", "memory.update", "memory.delete"])
@pytest.mark.parametrize("claim", ["missing", "other-org", "named"])
async def test_repository_read_authority_does_not_widen_member_writes(
    repository, monkeypatch, op_name, claim
):
    from server.code.app.member_writes import admitted_as_code_member, authorize_op
    from server.operations.registry import OPERATIONS_BY_NAME

    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=Role.VIEWER))
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=Role.VIEWER))
    auth = _admin()
    if claim == "other-org":
        auth = replace(auth, org="other", namespaces=(NS,))
    elif claim == "named":
        auth = replace(auth, namespaces=(NS,))
    await authz.check_authorized(auth, Role.VIEWER, ORG, NS)
    if claim == "named":
        await authorize_op(auth, OPERATIONS_BY_NAME[op_name], org=ORG, namespace=NS)
        assert admitted_as_code_member()
    else:
        with pytest.raises(PermissionError):
            await authorize_op(auth, OPERATIONS_BY_NAME[op_name], org=ORG, namespace=NS)
        assert not admitted_as_code_member()


@pytest.mark.parametrize("names_it", [False, True])
async def test_a_members_scoped_token_writes_only_where_it_names_the_repository(
    repository, monkeypatch, names_it
):
    """Through the real gate: a viewer member reads an org-readable repository with any
    token of the org, and writes its own team rows there only with one naming it."""
    from server.code.app.member_writes import admitted_as_code_member, authorize_op
    from server.operations.registry import OPERATIONS_BY_NAME

    repository[(ORG, NS)] = replace(
        repository[(ORG, NS)], classification="standard", org_readable=True
    )
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=Role.VIEWER))
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=Role.VIEWER))
    ranks = grant_cache.GrantMap({NS: grant_rank("viewer")})
    monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=ranks))
    ns, role = (NS, "viewer") if names_it else (STANDARD, "writer")
    auth = principal(org=ORG, namespaces=(ns,), service_account=False, ns_roles=((ns, role),))
    op = OPERATIONS_BY_NAME["memory.set"]
    if names_it:
        await authorize_op(auth, op, org=ORG, namespace=NS)
        assert admitted_as_code_member()
    else:
        with pytest.raises(PermissionError, match="acts for a member of this repository"):
            await authorize_op(auth, op, org=ORG, namespace=NS)
        assert not admitted_as_code_member()


@pytest.mark.parametrize("names_it", [False, True])
async def test_a_members_delegated_token_writes_only_where_it_names_the_repository(
    repository, monkeypatch, names_it
):
    """Through the real gate: a delegated token reads a repository that is not
    org-readable on its creator's grant alone, whatever its namespaces, and writes the
    member's own team rows there only when its namespaces name it."""
    from server.code.app.member_writes import admitted_as_code_member, authorize_op
    from server.operations.registry import OPERATIONS_BY_NAME

    repository[(ORG, NS)] = replace(repository[(ORG, NS)], classification="standard")
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=Role.VIEWER))
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=Role.VIEWER))
    monkeypatch.setattr(authz, "_check_creator", AsyncMock())
    auth = principal(
        Role.WRITER,
        org=ORG,
        namespaces=(NS if names_it else STANDARD,),
        subject="owner@example.com",
        service_account=False,
        creator="owner@example.com",
        parents=("parent-token",),
    )
    op = OPERATIONS_BY_NAME["memory.set"]
    if names_it:
        await authorize_op(auth, op, org=ORG, namespace=NS)
        assert admitted_as_code_member()
    else:
        with pytest.raises(PermissionError, match="acts for a member of this repository"):
            await authorize_op(auth, op, org=ORG, namespace=NS)
        assert not admitted_as_code_member()


@pytest.mark.parametrize("level", ["standard", "restricted"])
@pytest.mark.parametrize("unavailable", [False, True])
async def test_provisioning_precedes_repository_authority(
    repository, monkeypatch, level, unavailable
):
    from server.auth import login, scim
    from server.core.errors import BackendUnavailableError

    repository[(ORG, NS)] = replace(repository[(ORG, NS)], classification=level)
    check = AsyncMock(return_value=True)
    if unavailable:
        check.side_effect = login.SignInUnavailable("provisioning is unavailable")
    monkeypatch.setattr(scim, "refuses_auth", check)
    refusal = BackendUnavailableError if unavailable else authz.ActedForRefused
    with pytest.raises(refusal):
        await authz.check_authorized(_admin(), Role.VIEWER, ORG, NS)
    check.assert_awaited_once()


async def test_provisioning_precedes_standard_namespace_reach(repository, monkeypatch):
    from server.auth import scim

    check = AsyncMock(return_value=True)
    monkeypatch.setattr(scim, "refuses_auth", check)
    with pytest.raises(authz.ActedForRefused):
        await authz.check_authorized(_admin(), Role.ADMIN, ORG, STANDARD)
    check.assert_awaited_once()


async def test_a_reads_admin_check_answers_a_retry_while_the_registry_is_unreadable(
    repository, monkeypatch
):
    """Who sees unapproved drafts is an admin check, so it asks platform authority as a
    write does: with the registry unreadable and no grant, a 503 to retry, never drafts
    hidden or shown on a guess. The assistant's role line says `unknown`."""
    from server.assistant.app import runtime
    from server.core.errors import BackendUnavailableError
    from server.memory.app import learning_access

    empty = AsyncMock(return_value=grant_cache.GrantMap({}))
    monkeypatch.setattr(grant_cache, "grant_map", empty)
    with acting_as(_admin()):
        assert await learning_access.private_candidates_visible(ORG, STANDARD)
        assert await runtime._gate_role(_admin(), ORG, STANDARD) == "admin"
        monkeypatch.setattr(repo_registry, "registered", AsyncMock(side_effect=OSError("down")))
        with pytest.raises(BackendUnavailableError):
            await learning_access.private_candidates_visible(ORG, STANDARD)
        assert await runtime._gate_role(_admin(), ORG, STANDARD) == "unknown"


async def test_inspect_reads_the_policy_without_the_registry_and_reports_a_retry_as_unreadable(
    repository, monkeypatch
):
    """`memory.inspect` and `namespace.tune` ask who reads the extraction rules for one
    field. The org's admin is checked on the org, which reads no registry, so the field
    is read while the registry is down. A check that answers a retry leaves the field
    unread, never the whole report a 503, and marks the request the server's."""
    from server.auth import fail_closed, login, scim
    from server.core import request_work
    from server.memory.app import extraction_policy

    async def _policy(org: str, namespace: str) -> str:
        return "Never store PINs."

    monkeypatch.setattr(extraction_policy, "effective", _policy)
    request_work.begin()
    monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=grant_cache.GrantMap({})))
    monkeypatch.setattr(repo_registry, "registered", AsyncMock(side_effect=OSError("down")))
    with acting_as(_admin()):
        read = await extraction_policy.for_caller(ORG, STANDARD)
    assert read == extraction_policy.CallerPolicy("Never store PINs.", "", "")
    assert not fail_closed.answered_unverified()

    unread = AsyncMock(side_effect=login.SignInUnavailable("provisioning unread"))
    monkeypatch.setattr(scim, "refuses_auth", unread)
    with acting_as(_admin()):
        read = await extraction_policy.for_caller(ORG, STANDARD)
    assert read == extraction_policy.CallerPolicy(
        None, "the caller's access could not be read", "the caller's access was unreadable"
    )
    assert fail_closed.answered_unverified()
