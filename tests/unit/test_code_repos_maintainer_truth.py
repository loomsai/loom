"""The repository row tells the truth about who maintains it.

`readable=False` does not mean "nobody maintains it": an org admin whose
password-login token names only their own memory namespaces cannot read a
restricted entry (a restricted namespace must be NAMED by the token) and yet
is its maintainer. Every row carries `has_maintainer` (any active admin grant
on the entry, fail-open True), the unreadable row carries `my_role`, and
`unreadable_reason` says why the gate refused in the vocabulary the Join /
Request buttons speak (token_scope | not_member | closed)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.app import index_status
from server.code.app import repos as repos_mod
from server.core.errors import AuthInsufficientError
from server.operations.base import Role
from tests.unit.code_fixtures import repo_config

ORG = "clickhouse"
ME = "avery@x"
PRIVATE = "code-example-private"
MASTER = "code-clickhouse"
BRANCH = "code-clickhouse-26-1"


def _cfg(ns: str, classification: str = "standard"):
    return repo_config(
        org=ORG,
        namespace=ns,
        repo="ClickHouse/ClickHouse",
        git_branch="master",
        classification=classification,
        org_readable=False,
    )


@pytest.fixture
def plane(monkeypatch):
    """Three entries: master (admin = ME), the
    restricted private mirror (admin = ME), a release branch with viewers
    only. The gate is the real decision: master readable; private refused
    because the token does not name it; 26-1 refused because no grant."""
    import server.code.domain.index.repos as repos

    entries = [_cfg(MASTER), _cfg(PRIVATE, "restricted"), _cfg(BRANCH)]
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(index_status, "require_code_intel", lambda: None)

    async def _status(cfg):
        return SimpleNamespace(
            org=cfg.org,
            namespace=cfg.namespace,
            repo=cfg.repo,
            branch=cfg.git_branch,
            git_head="h",
            clone_head="h",
            fast_tier_lag=0,
            scip_lag=0,
            scip_py_lag=0,
            tier_health=[],
            state={},
            last_refresh_at="",
            counts={},
            chunks_total=0,
            chunks_embedded=0,
            embedding_coverage=1.0,
        )

    monkeypatch.setattr(index_status, "_repo_status", _status)
    index_status.reset_repo_status_cache()  # statuses are cached per (org, ns)

    async def _gate(auth, role, org=None, namespace=None, **_kw):
        if namespace != MASTER:
            raise PermissionError("cannot access")

    monkeypatch.setattr(authz, "check_authorized", _gate)
    policies = {(ORG, MASTER): "open", (ORG, PRIVATE): "approval", (ORG, BRANCH): "open"}
    state = {
        "policies": policies,
        "standing": {(ORG, MASTER): "member", (ORG, PRIVATE): "member"},
        "roles": {(ORG, MASTER): "admin", (ORG, PRIVATE): "admin"},
        "maintained": {(ORG, MASTER), (ORG, PRIVATE)},
    }

    async def _state(auth):
        kinds = dict.fromkeys(state["policies"], "code")
        return repos_mod._DirectoryState(
            state["policies"], kinds, state["standing"], state["roles"], state["maintained"]
        )

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    nc.reset()
    yield state
    nc.reset()
    set_current_auth(None)


def _login_token(namespaces=("u-avery",)) -> AuthInfo:
    """A password login: flat ADMIN, names only the user's own namespaces."""
    return AuthInfo(
        subject=ME,
        org=ORG,
        namespaces=tuple(namespaces),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["approval", "open"])
async def test_unreadable_restricted_row_says_maintained_by_me_under_token_scope(
    plane, policy: str
) -> None:
    """Under `approval` or `open`, a maintainer whose token does not name the repository
    keeps its request-only row, as `namespace.join` takes a caller holding a grant there."""
    from server.code.api.models_repos import CodeReposInput

    plane["policies"][(ORG, PRIVATE)] = policy
    set_current_auth(_login_token())
    by = {
        r.namespace: r for r in (await repos_mod.handle_code_repos(CodeReposInput(org=ORG))).repos
    }
    private = by[PRIVATE]
    assert private.readable is False
    assert private.has_maintainer is True, "an admin exists: never offer adopt"
    assert private.my_role == "admin", "the unreadable row names the caller's own role"
    assert private.unreadable_reason == "token_scope"
    assert private.git_head == "" and private.counts == {}, "still request-only: no contents"
    master = by[MASTER]
    assert master.readable and master.has_maintainer and master.unreadable_reason == ""


@pytest.mark.asyncio
async def test_a_request_on_a_restricted_open_repository_stays_listed_to_its_requester(
    plane,
) -> None:
    """A pending request there keeps the request-only row, with its Cancel."""
    from server.code.api.models_repos import CodeReposInput

    plane["policies"][(ORG, PRIVATE)] = "open"
    plane["standing"][(ORG, PRIVATE)] = "pending"
    del plane["roles"][(ORG, PRIVATE)]
    set_current_auth(_login_token())
    by = {
        r.namespace: r for r in (await repos_mod.handle_code_repos(CodeReposInput(org=ORG))).repos
    }
    assert (by[PRIVATE].readable, by[PRIVATE].my_status) == (False, "pending")


@pytest.mark.asyncio
async def test_branch_without_any_admin_is_the_only_ownerless_row(plane) -> None:
    from server.code.api.models_repos import CodeReposInput

    set_current_auth(_login_token())
    by = {
        r.namespace: r for r in (await repos_mod.handle_code_repos(CodeReposInput(org=ORG))).repos
    }
    branch = by[BRANCH]
    assert branch.readable is False and branch.has_maintainer is False
    assert branch.my_role == "" and branch.unreadable_reason == "not_member"
    assert [r.namespace for r in by.values() if not r.has_maintainer] == [BRANCH]


@pytest.mark.asyncio
async def test_token_naming_the_restricted_namespace_is_not_token_scope(plane) -> None:
    """Same grant, a token that names the namespace, gate still refusing
    (e.g. LOOM_RESTRICTED_SERVE=false): the reason is `closed`, not a
    re-sign-in hint the caller cannot act on."""
    from server.code.api.models_repos import CodeReposInput

    set_current_auth(_login_token(namespaces=("u-avery", PRIVATE)))
    by = {
        r.namespace: r for r in (await repos_mod.handle_code_repos(CodeReposInput(org=ORG))).repos
    }
    assert by[PRIVATE].unreadable_reason == "closed" and by[PRIVATE].my_role == "admin"


@pytest.mark.asyncio
async def test_failed_grants_read_fails_open_to_maintained(plane) -> None:
    """With the caller's grants unread, a refused row names no reason: the listing does
    not know whether the caller holds a grant."""
    from server.code.api.models_repos import CodeReposInput

    plane["maintained"] = None
    plane["roles"].clear()
    plane["standing"].clear()
    set_current_auth(_login_token())
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert out.repos and all(r.has_maintainer for r in out.repos)
    assert [r.unreadable_reason for r in out.repos if not r.readable] == ["", ""]


@pytest.mark.asyncio
async def test_a_failed_maintainers_read_leaves_no_rule(monkeypatch) -> None:
    """The maintainers read leaves with the rules' read: where it fails, the directory
    state holds no rule, so the gate lists no request-only row, as after a failed rules
    read, and leaves each grant read to itself."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            row = {"visibility": "private", "requires_approval": 1, "kind": "code"}
            return [
                {
                    **row,
                    "org": ORG,
                    "namespace": MASTER,
                    "join_policy": "approval",
                    "classification": "standard",
                }
            ]

    async def _fails(*_a: object) -> set[tuple[str, str]]:
        raise RuntimeError("maintainers read failed")

    monkeypatch.setattr(repos, "configured_repos", lambda: [_cfg(MASTER)])
    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    monkeypatch.setattr(repos_mod, "_maintained_entries", _fails)
    state = await repos_mod._repo_directory_state(None)
    assert (state.policies, state.kinds, state.maintained) == ({}, {}, None)


@pytest.mark.asyncio
async def test_directory_state_reads_no_deleted_namespace(monkeypatch) -> None:
    """A namespace deleted from the directory (a newer version with `active` false over
    its active row) has no rule and no kind there, as the join and namespace.browse read
    it: the gate lists it to nobody it refuses, where it offered a join that answers as
    for an absent name."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod
    from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    monkeypatch.setattr(repos, "configured_repos", lambda: [_cfg(MASTER), _cfg(BRANCH)])
    # MASTER's row is restricted; BRANCH's is too, under a newer version that deleted it,
    # which carries every column forward as namespace.delete writes it.
    shapes = (
        (MASTER, 1, "now()", "restricted"),
        (BRANCH, 1, "now() - 60", "restricted"),
        (BRANCH, 0, "now()", "restricted"),
    )
    rows = ", ".join(
        f"('{ORG}', '{ns}', 'code', 'private', 'approval', 0, '{cls}', {live}, now(), {at})"
        for ns, live, at, cls in shapes
    )
    ch = LocalCH(
        ddl("namespaces"),
        ddl("namespace_grants"),
        "INSERT INTO loom.namespaces (org, namespace, kind, visibility, join_policy, "
        f"requires_approval, classification, active, created_at, updated_at) VALUES {rows}",
    )
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    state = await repos_mod._repo_directory_state(None)
    assert (state.policies, state.kinds) == ({(ORG, MASTER): "approval"}, {(ORG, MASTER): "code"})
    assert state.restricted_rows == frozenset({(ORG, MASTER)})
    assert state.maintained == set()


@pytest.mark.asyncio
async def test_directory_state_reads_grants_stored_in_another_case_on_clickhouse(
    monkeypatch,
) -> None:
    """A grant stored under another spelling of the caller's subject (`Avery@X`, and a role
    padded as ` Writer `) is the caller's, read by the real statement: a member there with
    the role the gate reads, and a request beside it as waiting."""
    import server.auth.default_namespace as default_namespace
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod
    from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    monkeypatch.setattr(repos, "configured_repos", lambda: [_cfg(MASTER), _cfg(BRANCH)])
    monkeypatch.setattr(default_namespace, "auth_off_subject", lambda: ME)
    namespaces = ", ".join(
        f"('{ORG}', '{ns}', 'code', 'private', 'approval', 0, 'standard', 1, now(), now())"
        for ns in (MASTER, BRANCH)
    )
    grants = (
        f"('{ORG}', '{MASTER}', 'Avery@X', ' Writer ', 'active', 'ann', 1), "
        f"('{ORG}', '{BRANCH}', 'AVERY@x', 'viewer', 'pending', 'AVERY@x', 1)"
    )
    ch = LocalCH(
        ddl("namespaces"),
        ddl("namespace_grants"),
        "INSERT INTO loom.namespaces (org, namespace, kind, visibility, join_policy, "
        f"requires_approval, classification, active, created_at, updated_at) VALUES {namespaces}",
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status, granted_by, "
        f"version) VALUES {grants}",
    )
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    state = await repos_mod._repo_directory_state(None)
    assert state.standing == {(ORG, MASTER): "member", (ORG, BRANCH): "pending"}
    assert state.roles == {(ORG, MASTER): "writer"}


@pytest.mark.asyncio
async def test_directory_state_reads_admin_grants_for_all_keys_once(monkeypatch) -> None:
    """The maintained set is one grouped read over the grants table for every
    configured key: the entries with an active admin, whoever holds it."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod

    entries = [_cfg(MASTER), _cfg(PRIVATE, "restricted"), _cfg(BRANCH)]
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    statements: list[str] = []

    class _CH:
        async def query_all(self, sql, params=None):
            statements.append(" ".join(sql.split()))
            if "SELECT person, address FROM loom.person_aliases" in sql:  # no email alias
                return []
            if "contact_email" in sql:  # the alias pair
                return [{"owner_email": ME, "contact_email": "me@example.com"}]
            if "FROM loom.namespaces FINAL" in sql:
                return [
                    {
                        "org": ORG,
                        "namespace": ns,
                        "visibility": "private",
                        "requires_approval": False,
                        "kind": "code",
                        "join_policy": "open",
                        "classification": "standard",
                    }
                    for ns in (MASTER, PRIVATE, BRANCH)
                ]
            if "GROUP BY org, namespace" in sql:
                assert "role = 'admin'" in sql and "revoked_at IS NULL" in sql
                assert set(params["keys"]) == {(ORG, MASTER), (ORG, PRIVATE), (ORG, BRANCH)}
                return [{"org": ORG, "namespace": MASTER}, {"org": ORG, "namespace": PRIVATE}]
            # The caller's spellings in the entry's org, as the gate reads them there.
            assert "(org, lower(subject)) IN {subs:Array(Tuple(String, String))}" in sql
            assert params["subs"] == [(ORG, ME), (ORG, "me@example.com")]
            return [{"org": ORG, "namespace": PRIVATE, "status": "active", "role": "admin"}]

    from server.auth import aliases as _al

    _al._CACHE.clear()
    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    state = await repos_mod._repo_directory_state(_login_token())
    assert state.maintained == {(ORG, MASTER), (ORG, PRIVATE)}
    assert state.roles == {(ORG, PRIVATE): "admin"}
    assert state.standing == {(ORG, PRIVATE): "member"}
    assert set(state.kinds.values()) == {"code"}
    assert len(state.policies) == 3 and sum("GROUP BY org, namespace" in s for s in statements) == 1


@pytest.mark.asyncio
async def test_directory_state_reads_the_callers_grants_in_any_case(monkeypatch) -> None:
    """The caller's grants match whatever the case of the stored subject, as the gate's
    own grant read does. Of one person's rows on a namespace, the active one whose role
    ranks highest by its exact name counts, read in any case or padding, as the gate reads
    it; a grant outranks a request, and a pending row alone is a request, standing but no
    role. A row of any other status counts for nothing, as the gate's `LIVE_GRANT` reads
    only an active one."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod

    other = "code-clickhouse-25-8"
    blank = "code-clickhouse-25-3"
    monkeypatch.setattr(
        repos,
        "configured_repos",
        lambda: [_cfg(MASTER), _cfg(BRANCH), _cfg(PRIVATE), _cfg(other), _cfg(blank)],
    )
    seen: dict[str, Any] = {}

    class _CH:
        async def query_all(self, sql, params=None):
            if "contact_email" in sql or "GROUP BY org, namespace" in sql:
                return []
            if "FROM loom.namespaces FINAL" in sql:
                return []
            seen["sql"], seen["subs"] = " ".join(sql.split()), params["subs"]
            return [
                {"org": ORG, "namespace": MASTER, "status": "active", "role": "admin"},
                {"org": ORG, "namespace": MASTER, "status": "active", "role": "viewer"},
                {"org": ORG, "namespace": BRANCH, "status": "active", "role": " Writer "},
                {"org": ORG, "namespace": BRANCH, "status": "pending", "role": "viewer"},
                {"org": ORG, "namespace": PRIVATE, "status": "pending", "role": "viewer"},
                # The gate's read orders by the exact name: `viewer` outranks `Admin`.
                {"org": ORG, "namespace": other, "status": "active", "role": "Admin"},
                {"org": ORG, "namespace": other, "status": "active", "role": "viewer"},
                {"org": ORG, "namespace": blank, "status": "", "role": "admin"},
            ]

    from server.auth import aliases as _al

    _al._CACHE.clear()
    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    token = replace(_login_token(), subject="Avery@X")
    state = await repos_mod._repo_directory_state(token)
    assert "(org, lower(subject)) IN {subs:Array(Tuple(String, String))}" in seen["sql"]
    assert seen["subs"] == [(ORG, "avery@x")]
    assert state.standing == {
        (ORG, MASTER): "member",
        (ORG, BRANCH): "member",
        (ORG, PRIVATE): "pending",
        (ORG, other): "member",
    }
    assert state.roles == {
        (ORG, MASTER): "admin",
        (ORG, BRANCH): "writer",
        (ORG, other): "viewer",
    }


DOCS = "code-clickhouse-docs"  # an entry the inheriting account holds no row on
LOWER = "code-clickhouse-lower"  # its own viewer grant, its creator's writer
UNHELD = "code-clickhouse-unheld"  # its creator's map ranks it 0 (no live grant)
ABSENT = "code-clickhouse-absent"  # its creator's map has no key for it


def _wire_inheriting_account(
    monkeypatch, *, map_fails: bool = False, account_fails: bool = False
) -> list[str]:
    """Configured entries and a fake directory for an inheriting account `sa:bot` whose
    row lives in ORG. The account holds a writer grant on BRANCH, a request on MASTER, a
    viewer grant on LOWER and nothing on DOCS. Its creator `ann` holds writer on LOWER, no
    live grant on UNHELD (ranked 0) or ABSENT (no key), and viewer on every other ORG
    entry, among them PRIVATE, whose directory row restricts it, and `snap`, which the
    classification snapshot restricts; it also holds viewer on `code-other`, a namespace
    of ORG that is no entry, named like the other org's entry. With `map_fails` the
    creator's grant-map read fails; with `account_fails` the account-row read fails.
    Returns the orgs the account row is read in."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod
    import server.core.grant_cache as grant_cache
    from server.auth import aliases as _al
    from server.auth import service_accounts

    snap = "code-clickhouse-snap"
    other = repo_config(org="other", namespace="code-other", repo="o/o", git_branch="main")
    monkeypatch.setattr(
        repos,
        "configured_repos",
        lambda: [
            *(_cfg(ns) for ns in (MASTER, BRANCH, DOCS, LOWER, UNHELD, ABSENT, PRIVATE, snap)),
            other,
        ],
    )
    monkeypatch.setattr(nc, "is_restricted_cached", lambda org, ns: ns == snap)
    row = {"visibility": "private", "requires_approval": 1, "kind": "code"}

    class _CH:
        async def query_all(self, sql, params=None):
            # The account's grants: writer on BRANCH, a request on MASTER, viewer on LOWER.
            if "lower(subject)) IN" in sql:
                held = [(BRANCH, "active", "writer"), (MASTER, "pending", "writer")]
                held.append((LOWER, "active", "viewer"))
                return [
                    {"org": ORG, "namespace": ns, "status": st, "role": r, "spelling": "sa:bot"}
                    for ns, st, r in held
                ]
            if "FROM loom.namespaces FINAL" in sql:  # PRIVATE's row restricts it
                restricted = {"join_policy": "approval", "classification": "restricted"}
                return [{**row, **restricted, "org": ORG, "namespace": PRIVATE}]
            return []

    asked: list[str] = []

    async def _inherits(org: str, sub: str, **_k: Any) -> str | None:
        asked.append(org)
        return "ann" if sub == "sa:bot" and org == ORG else None

    async def _map(org: str, subject: str) -> grant_cache.GrantMap:
        if map_fails:
            raise RuntimeError("grants table unreachable")
        # "code-other" here is a namespace of ORG named like the other org's entry.
        ranks = dict.fromkeys([MASTER, BRANCH, DOCS, PRIVATE, snap, "code-other"], 1)
        ranks |= {LOWER: 2, UNHELD: 0}
        return grant_cache.GrantMap(ranks=ranks if (org, subject) == (ORG, "ann") else {})

    async def _unreadable(org: str, *_a: Any, **_k: Any) -> None:
        asked.append(org)
        raise RuntimeError("service_accounts unreachable")

    _al._CACHE.clear()
    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    if account_fails:
        monkeypatch.setattr(service_accounts, "_creator_row", _unreadable)
    else:
        monkeypatch.setattr(service_accounts, "read_inheriting_creator", _inherits)
    monkeypatch.setattr(grant_cache, "grant_map", _map)
    return asked


def _sa_token(**kw: Any) -> AuthInfo:
    """A service-account token whose claim names none of the configured entries."""
    token = AuthInfo(
        subject="sa:bot",
        org=ORG,
        namespaces=("u-bot",),
        roles=(Role.VIEWER,),
        is_service_account=True,
    )
    return replace(token, **kw)


def _gate_reads_no_classification(monkeypatch) -> None:
    async def _no(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(authz, "may_be_restricted", _no)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", _no)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token_kw", "asked_orgs", "inherited"),
    [
        ({}, [ORG], True),
        ({"org": "*"}, [ORG, "other"], True),
        ({"subject": "sa:child", "creator": "sa:bot"}, [], False),
    ],
    ids=["inherits", "org-wide", "delegated"],
)
async def test_directory_state_reads_an_inheriting_account_through_its_creator(
    monkeypatch, token_kw: dict[str, str], asked_orgs: list[str], inherited: bool
) -> None:
    """A service account that inherits its creator's grants holds the creator's live role
    on an entry where it holds no active grant of its own, a request of its own included,
    as the gate's grant read (`authz._lookup_grant`) gives it, and its own where it holds
    one; not on a repository its directory row or the classification snapshot restricts,
    where the gate reads no inheritance, nor on another org's entry from a same-named
    namespace of its own org. Its standing stays its own rows. It reads the account row in
    each entry's org, as the gate does, so an org-wide (`*`) token inherits too. The gate,
    handed that role, admits a token whose claim leaves the repository out. A delegated
    token reads as its creator, whose gate reads no inheritance (`authz._check_delegated`),
    so it gains nothing more."""
    asked = _wire_inheriting_account(monkeypatch)
    token = _sa_token(**token_kw)
    state = await repos_mod._repo_directory_state(token)
    assert asked == asked_orgs
    # The account's own grant wins over a higher creator grant (LOWER), as in the gate;
    # where the creator holds no live grant (UNHELD, ABSENT), nothing is inherited.
    assert state.roles == {
        (ORG, BRANCH): "writer",
        (ORG, LOWER): "viewer",
        **({(ORG, MASTER): "viewer", (ORG, DOCS): "viewer"} if inherited else {}),
    }
    # The standing stays the account's own rows: a `member` status on DOCS would read in
    # the dashboard as a row of its own, capping a token that names it.
    assert state.standing == {
        (ORG, BRANCH): "member",
        (ORG, MASTER): "pending",
        (ORG, LOWER): "member",
    }
    if not inherited:
        return

    # The listing's gate, handed the creator's role, lists readable what the claim does
    # not cover, and reads no grant of its own; the gate handed none refuses.
    async def _never(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the gate read a grant")

    monkeypatch.setattr(authz, "_lookup_grant", _never)
    _gate_reads_no_classification(monkeypatch)
    with pytest.raises(PermissionError):
        await authz.check_authorized(
            token, Role.VIEWER, org=ORG, namespace=MASTER, known_grant=None
        )
    assert await repos_mod._listing_gate(token, _cfg(MASTER), state) is True


@pytest.mark.asyncio
async def test_a_delegated_token_lists_its_own_standing_and_the_role_its_gate_admits(
    monkeypatch,
) -> None:
    """A delegated token's gate reads its creator's live grant within the token's own claim
    (`authz._check_delegated`), and a leave or a withdraw acts on the token's own rows. So
    `my_status` is the token's own standing and `my_role` the creator's role within the
    claim, while the creator's rows are what the gate is handed and what lists an entry to
    the token. Its own grant counts only on a restricted entry its claim names."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod
    from server.auth import aliases as _al

    monkeypatch.setattr(
        repos, "configured_repos", lambda: [_cfg(ns) for ns in (MASTER, BRANCH, LOWER, PRIVATE)]
    )
    snapshot: set[str] = set()  # what the gate's classification restricts
    monkeypatch.setattr(nc, "is_restricted_cached", lambda _org, ns: ns in snapshot)
    held = {
        "ann": [
            (MASTER, "active", "admin"),
            (BRANCH, "pending", "writer"),
            (PRIVATE, "active", "admin"),
        ],
        "sa:child": [(LOWER, "active", "viewer"), (PRIVATE, "active", "viewer")],
    }

    class _CH:
        async def query_all(self, sql, params=None):
            if "lower(subject)) IN" in sql:
                subs = {s for _org, s in params["subs"]}
                return [
                    {"org": ORG, "namespace": ns, "status": st, "role": role, "spelling": who}
                    for who, rows in held.items()
                    if who in subs
                    for ns, st, role in rows
                ]
            if "FROM loom.namespaces FINAL" in sql:
                return [
                    {
                        "org": ORG,
                        "namespace": PRIVATE,
                        "visibility": "private",
                        "requires_approval": 1,
                        "kind": "code",
                        "join_policy": "approval",
                        "classification": "restricted",
                    }
                ]
            return []

    _al._CACHE.clear()
    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    token = _sa_token(
        subject="sa:child", creator="ann", namespaces=("*", PRIVATE), roles=(Role.WRITER,)
    )
    state = await repos_mod._repo_directory_state(token)
    assert state.roles == {(ORG, MASTER): "admin", (ORG, PRIVATE): "admin"}
    assert state.standing == {
        (ORG, MASTER): "member",
        (ORG, BRANCH): "pending",
        (ORG, PRIVATE): "member",
    }

    def listed(key: str, auth: AuthInfo = token) -> tuple[str, str]:
        k = (ORG, key)
        return repos_mod._my_status(auth, state, k), repos_mod._my_role(
            auth, state, k, readable=True
        )

    # The creator's admin, within a writer claim; no grant of the token's own to leave.
    assert listed(MASTER) == ("none", "writer")
    # Where the gate refused the read (it may refuse before reading the classification,
    # whose snapshot is then cold), it admits the token at no role.
    assert repos_mod._my_role(token, state, (ORG, MASTER), readable=False) == ""
    assert listed(BRANCH) == ("none", "")
    # The token's own grant, which a leave ends, admits nothing where the creator holds none.
    assert listed(LOWER) == ("member", "")
    # The directory row restricts PRIVATE before the gate's snapshot does: the gate admits
    # the creator's grant within the claim, and so does the role.
    assert listed(PRIVATE) == ("member", "writer")
    # A restricted entry the claim names: the creator's grant and its own, the lower.
    snapshot.add(PRIVATE)
    assert listed(PRIVATE) == ("member", "viewer")
    unnamed = replace(token, namespaces=("*",))
    assert listed(PRIVATE, unnamed) == ("member", "")

    # A refused closed entry is listed where the token holds its own row, so its leave
    # reaches that row; hidden where neither it nor its creator holds one.
    async def _refused(*_a: Any, **_k: Any) -> None:
        raise PermissionError("no grant")

    monkeypatch.setattr(authz, "check_authorized", _refused)
    closed = state._replace(policies={(ORG, LOWER): "closed", (ORG, MASTER + "-x"): "closed"})
    assert await repos_mod._listing_gate(token, _cfg(LOWER), closed) is False
    assert await repos_mod._listing_gate(token, _cfg(MASTER + "-x"), closed) is None

    # A token minted for its creator's own subject: each row counts as the creator's and
    # as the token's own.
    _al._CACHE.clear()
    own = replace(token, subject="ann")
    state = await repos_mod._repo_directory_state(own)
    assert state.roles == state.own_roles == {(ORG, MASTER): "admin", (ORG, PRIVATE): "admin"}
    assert listed(MASTER, auth=own) == ("member", "writer")


@pytest.mark.asyncio
async def test_a_failed_creator_grant_map_read_leaves_each_gate_its_own_read(
    monkeypatch,
) -> None:
    """A failed read of an inheriting account's creator's grant map leaves `maintained`
    unset, so each entry's gate reads its grant itself (`authz._lookup_grant`, which reads
    the inheritance)."""
    _wire_inheriting_account(monkeypatch, map_fails=True)
    token = _sa_token()
    state = await repos_mod._repo_directory_state(token)
    assert state.maintained is None
    looked: list[tuple[str, str, str]] = []

    async def _lookup(org: str, namespace: str, subject: str) -> Role:
        looked.append((org, namespace, subject))
        return Role.VIEWER

    monkeypatch.setattr(authz, "_lookup_grant", _lookup)
    _gate_reads_no_classification(monkeypatch)
    assert await repos_mod._listing_gate(token, _cfg(MASTER), state) is True
    assert looked == [(ORG, MASTER, "sa:bot")]


@pytest.mark.asyncio
async def test_an_org_wide_token_reads_its_account_rows_a_few_at_a_time(monkeypatch) -> None:
    """An org-wide token reaches every configured org. Its account-row and grant-map reads
    each hold a ClickHouse connection, so one listing runs a few at a time
    (`repos._READS_AT_ONCE`) and leaves the pool to other requests."""
    import server.core.grant_cache as grant_cache
    from server.auth import service_accounts

    in_flight = peak = 0

    async def _held(result: Any) -> Any:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0)
        in_flight -= 1
        return result

    async def _inherits(org: str, sub: str, **_k: Any) -> str | None:
        return await _held("ann")

    async def _map(org: str, subject: str) -> grant_cache.GrantMap:
        return await _held(grant_cache.GrantMap(ranks={"code-x": 1}))

    monkeypatch.setattr(service_accounts, "read_inheriting_creator", _inherits)
    monkeypatch.setattr(grant_cache, "grant_map", _map)
    keys = [(f"org-{i:02d}", "code-x") for i in range(20)]
    roles = await repos_mod._inherited_roles("*", "sa:bot", keys, {}, set())
    assert roles == dict.fromkeys(keys, "viewer")
    assert peak == repos_mod._READS_AT_ONCE


@pytest.mark.asyncio
async def test_a_failed_account_row_read_reads_as_no_inheritance(monkeypatch) -> None:
    """A failed read of the account row reads as no inheritance
    (`service_accounts.read_inheriting_creator`), as the gate's own read does: the listing
    keeps the grants it read (`maintained` set), the account's own grants and request stand
    alone, and the answer notes the lost read, naming no org. A listing whose read works
    notes nothing."""
    from server.observability import degradations

    asked = _wire_inheriting_account(monkeypatch, account_fails=True)
    degradations.begin()
    state = await repos_mod._repo_directory_state(_sa_token())
    assert asked == [ORG]  # the failing read ran
    assert state.maintained is not None
    assert state.roles == {(ORG, BRANCH): "writer", (ORG, LOWER): "viewer"}
    assert state.standing == {
        (ORG, BRANCH): "member",
        (ORG, MASTER): "pending",
        (ORG, LOWER): "member",
    }
    assert degradations.current() == ["identity: account_row_unread (RegistryUnreadable)"]

    _wire_inheriting_account(monkeypatch)
    degradations.begin()
    state = await repos_mod._repo_directory_state(_sa_token())
    assert state.roles[(ORG, MASTER)] == "viewer"  # read through the creator
    assert degradations.current() == []


@pytest.mark.asyncio
async def test_an_org_wide_token_notes_its_unread_account_rows_once(monkeypatch) -> None:
    """An org-wide token reads its account row in every configured org. Where the read
    fails in several, the entries of those orgs inherit nothing, the other orgs' entries
    keep the creator's role, and the listing notes the lost read once."""
    import server.core.grant_cache as grant_cache
    from server.auth import service_accounts
    from server.observability import degradations

    async def _inherits(org: str, sub: str, **_k: Any) -> str | None:
        if org in ("org-01", "org-03"):
            raise service_accounts.RegistryUnreadable("the registry could not be read")
        return "ann"

    async def _map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={"code-x": 1})

    monkeypatch.setattr(service_accounts, "read_inheriting_creator", _inherits)
    monkeypatch.setattr(grant_cache, "grant_map", _map)
    keys = [(f"org-{i:02d}", "code-x") for i in range(5)]
    degradations.begin()
    roles = await repos_mod._inherited_roles("*", "sa:bot", keys, {}, set())
    assert roles == dict.fromkeys([keys[0], keys[2], keys[4]], "viewer")
    assert degradations.current() == ["identity: account_row_unread (RegistryUnreadable)"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "unverified"),
    [(PermissionError, False), (PermissionError, True), (AuthInsufficientError, True)],
    ids=["refused", "refused-without-a-read", "coded-refusal-without-a-read"],
)
async def test_a_refusal_made_without_a_read_is_noted(
    monkeypatch, refusal: type[PermissionError], unverified: bool
) -> None:
    """A refusal the gate marks `unverified` was made without a read the check needed: the
    listing lists or hides the entry as for any refusal and notes that the gate could not
    check, as it does for a check that raised. The note carries no text of the refusal,
    which names the entry: the entry with no directory row is hidden. A plain refusal is
    the answer and notes nothing."""
    from server.observability import degradations

    async def _refused(
        _auth: Any, _role: Any, org: str = "", namespace: str = "", **_k: Any
    ) -> None:
        exc = refusal(f"viewer is required on namespace '{org}/{namespace}'")
        if unverified:
            exc.unverified = True  # type: ignore[attr-defined]
        raise exc

    monkeypatch.setattr(authz, "check_authorized", _refused)
    monkeypatch.setattr(nc, "is_restricted_cached", lambda _org, _ns: False)
    token = replace(_login_token(), roles=(Role.VIEWER,))
    state = repos_mod._DirectoryState(
        {(ORG, BRANCH): "open"}, {(ORG, BRANCH): "code"}, {}, {}, set()
    )
    degradations.begin()
    assert await repos_mod._listing_gate(token, _cfg(BRANCH), state) is False  # request-only
    assert await repos_mod._listing_gate(token, _cfg(MASTER), state) is None  # no row: hidden
    # The whole note: no reason, so no org and no entry name rides in it.
    assert degradations.current() == (["identity: listing_gate_unchecked"] if unverified else [])


@pytest.mark.asyncio
async def test_directory_state_grants_read_failure_yields_none(monkeypatch) -> None:
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod

    monkeypatch.setattr(repos, "configured_repos", lambda: [_cfg(MASTER)])

    class _CH:
        async def query_all(self, sql, params=None):
            if "FROM loom.namespaces FINAL" in sql:
                return []
            raise RuntimeError("grants table unreachable")

    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    assert (await repos_mod._repo_directory_state(_login_token())).maintained is None


@pytest.mark.asyncio
async def test_directory_state_caller_grants_failure_leaves_the_gate_its_own_read(
    monkeypatch,
) -> None:
    """The maintainers read landed but the caller's grants read failed: `maintained`
    stays None, so the gate is not told "this caller holds no grant" and reads each
    grant itself instead of refusing every grant-only entry."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod

    monkeypatch.setattr(repos, "configured_repos", lambda: [_cfg(MASTER)])

    class _CH:
        async def query_all(self, sql, params=None):
            if "FROM loom.namespaces FINAL" in sql:
                return []
            if "GROUP BY org, namespace" in sql:
                return [{"org": ORG, "namespace": MASTER}]
            if "lower(subject)) IN" not in sql:
                return []
            raise RuntimeError("grants read timed out")

    from server.auth import aliases as _al

    _al._CACHE.clear()
    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    state = await repos_mod._repo_directory_state(_login_token())
    assert state.maintained is None and state.roles == {}
    known = repos_mod._known_grant_kw(
        state.roles, (ORG, MASTER), grants_read=state.maintained is not None
    )
    assert known == {}


@pytest.mark.asyncio
async def test_an_org_wide_token_reads_the_callers_spellings_in_each_org(monkeypatch) -> None:
    """A `*` token reaches every configured org, and the directory ties a person's
    spellings per org: the caller's grants are read under each org's own, as the gate
    reads them in the entry's org, so a grant stored under the email tied in one org
    counts there and not in another."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod
    from server.auth import aliases

    other = "other-org"
    there = repo_config(
        org=other, namespace="code-there", repo="x/y", git_branch="main", org_readable=False
    )
    monkeypatch.setattr(repos, "configured_repos", lambda: [_cfg(MASTER), there])
    tied = {ORG: [ME, "me@example.com"], other: [ME, "Avery@Other.Example"]}

    async def _spellings(org: str, subject: str, **_k: Any) -> list[str]:
        return tied.get(org, [subject])

    # The other org's email stored on this org's entry is not the caller's spelling here.
    stored = [(other, "code-there", "Avery@Other.Example"), (ORG, MASTER, "avery@other.example")]
    seen: dict[str, Any] = {}

    class _CH:
        async def query_all(self, sql, params=None):
            if "FROM loom.namespaces FINAL" in sql or "GROUP BY org, namespace" in sql:
                return []
            seen["subs"] = params["subs"]
            return [
                {"org": o, "namespace": ns, "status": "active", "role": "viewer"}
                for o, ns, sub in stored
                if (o, sub.lower()) in params["subs"]
            ]

    monkeypatch.setattr(aliases, "subject_aliases", _spellings)
    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    state = await repos_mod._repo_directory_state(replace(_login_token(), org="*"))
    assert seen["subs"] == [
        (ORG, ME),
        (ORG, "me@example.com"),
        (other, ME),
        (other, "avery@other.example"),
    ]
    assert state.standing == {(other, "code-there"): "member"}


@pytest.mark.asyncio
async def test_a_platform_admin_keeps_its_grants_in_an_org_it_acts_in(monkeypatch) -> None:
    """A platform admin may act in every org (`authz.may_act_in_org`), and the gate reads
    its grant in the entry's org, so the listing reads its spellings there too: the
    repository it maintains in another org keeps its role."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod
    from server.auth import aliases

    monkeypatch.setattr(repos, "configured_repos", lambda: [_cfg(MASTER)])

    async def _alone(org: str, subject: str, **_k: Any) -> list[str]:
        return [subject]

    class _CH:
        async def query_all(self, sql, params=None):
            if "FROM loom.namespaces FINAL" in sql or "GROUP BY org, namespace" in sql:
                return []
            if (ORG, ME) not in params["subs"]:
                return []
            return [{"org": ORG, "namespace": MASTER, "status": "active", "role": "admin"}]

    monkeypatch.setattr(aliases, "subject_aliases", _alone)
    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    admin = replace(_login_token(), org="dev", roles=(Role.PLATFORM_ADMIN,))
    state = await repos_mod._repo_directory_state(admin)
    assert state.roles == {(ORG, MASTER): "admin"}
    assert state.standing == {(ORG, MASTER): "member"}


@pytest.mark.asyncio
@pytest.mark.parametrize("grants", ["read", "failed"])
async def test_a_failed_grants_read_lists_no_closed_entry_to_its_requester(
    monkeypatch, grants: str
) -> None:
    """A closed entry is listed to its members and requesters only. With the caller's
    grants unread, the listing cannot tell a requester from a stranger, so it lists the
    entry to neither rather than confirm the name on a guess, and notes the failure."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch_mod
    from server.observability import degradations

    monkeypatch.setattr(repos, "configured_repos", lambda: [_cfg(MASTER)])
    noted: list[str] = []
    monkeypatch.setattr(degradations, "partial", lambda _p, effect, _r="": noted.append(effect))

    class _CH:
        async def query_all(self, sql, params=None):
            if "FROM loom.namespaces FINAL" in sql:
                return [
                    {
                        "org": ORG,
                        "namespace": MASTER,
                        "visibility": "private",
                        "requires_approval": False,
                        "kind": "code",
                        "join_policy": "closed",
                        "classification": "standard",
                    }
                ]
            if "GROUP BY org, namespace" in sql or "contact_email" in sql:
                return []
            if grants == "failed":
                raise RuntimeError("grants read timed out")
            return [{"org": ORG, "namespace": MASTER, "status": "pending", "role": "viewer"}]

    async def _refused(*_a: Any, **_k: Any) -> None:
        raise PermissionError("no grant")

    from server.auth import aliases as _al

    _al._CACHE.clear()
    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    monkeypatch.setattr(authz, "check_authorized", _refused)
    requester = replace(_login_token(), roles=(Role.VIEWER,))
    state = await repos_mod._repo_directory_state(requester)
    listed = await repos_mod._listing_gate(requester, _cfg(MASTER), state)
    if grants == "read":
        assert listed is False and noted == []  # request-only, its standing shown
    else:
        assert listed is None and noted == ["directory_state_unread"]


def test_new_fields_default_so_older_rows_are_unchanged() -> None:
    from server.code.api.models_repos import CodeRepoSummary

    row = CodeRepoSummary(org=ORG, namespace=MASTER, repo="r", branch="b")
    assert row.has_maintainer is True and row.unreadable_reason == "" and row.my_role == ""


@pytest.mark.asyncio
async def test_a_readable_row_carries_the_tier_records_and_an_unreadable_one_none(
    plane, monkeypatch
) -> None:
    from server.code.api.models_repos import CodeReposInput
    from server.code.api.models_status import CodeTierHealth

    failing = CodeTierHealth(tier="clang", state="failing", kind="credential", lag_commits=413)

    async def _status(cfg):
        return SimpleNamespace(
            org=cfg.org,
            namespace=cfg.namespace,
            repo=cfg.repo,
            branch=cfg.git_branch,
            git_head="h",
            clone_head="h",
            fast_tier_lag=0,
            scip_lag=413,
            scip_py_lag=0,
            tier_health=[failing],
            state={},
            last_refresh_at="",
            counts={},
            chunks_total=0,
            chunks_embedded=0,
            embedding_coverage=1.0,
        )

    monkeypatch.setattr(index_status, "_repo_status", _status)
    index_status.reset_repo_status_cache()
    set_current_auth(_login_token())
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    by = {r.namespace: r for r in out.repos}
    assert by[MASTER].tier_health == [failing]
    assert by[PRIVATE].tier_health == []  # an unreadable row shows nothing of the index
