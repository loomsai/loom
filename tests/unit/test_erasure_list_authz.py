"""erasure.list namespace scoping — mirrors the audit.list rule.

A non-admin is narrowed to their own namespaces; a `*`-wildcard / operator
token gets the org-wide view (resolve_my_namespaces strips `*`, so the handler
must short-circuit on the wildcard rather than narrow to an empty set). CH-free.
"""

from __future__ import annotations

import json

import pytest

from server.auth.jwt import AuthInfo
from server.core.errors import BACKEND_NOT_NOW
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE


def _auth(subject, namespaces, roles):
    return AuthInfo(
        subject=subject,
        org="dev",
        namespaces=namespaces,
        roles=roles,
        is_service_account=False,
    )


class _CH:
    def __init__(self) -> None:
        self.queried = False

    async def query_all(self, *a, **k):
        self.queried = True
        return []


@pytest.mark.asyncio
async def test_wildcard_token_gets_org_wide_view(monkeypatch) -> None:
    """Regression guard: a `*`-namespace operator token must not be narrowed
    to nothing — it reaches every namespace, so it sees the org-wide list."""
    import server.auth.context as ctx
    from server.erasure.api.erasure import ErasureListInput
    from server.erasure.app import handlers as h

    monkeypatch.setattr(
        ctx, "current_auth", lambda: _auth("svc", ("*",), (Role.ADMIN, Role.WRITER))
    )

    async def _mine(org, subject=None):  # pragma: no cover - wildcard shouldn't call it
        raise AssertionError("wildcard token must not be narrowed via resolve_my_namespaces")

    monkeypatch.setattr(ctx, "resolve_my_namespaces", _mine)
    import server.core.ch as chmod

    ch = _CH()
    monkeypatch.setattr(chmod, "get_client", lambda: ch)
    out = await h.handle_erasure_list(ErasureListInput(org="dev"))
    assert ch.queried is True
    assert out.rows == []


@pytest.mark.asyncio
async def test_non_admin_with_no_namespaces_is_empty(monkeypatch) -> None:
    """A non-admin, non-wildcard caller with zero accessible namespaces sees
    nothing — and we don't even hit ClickHouse."""
    import server.auth.context as ctx
    from server.erasure.api.erasure import ErasureListInput
    from server.erasure.app import handlers as h

    monkeypatch.setattr(ctx, "current_auth", lambda: _auth("bob", ("bobs-ns",), (Role.VIEWER,)))

    async def _mine(org, subject=None):
        return []

    monkeypatch.setattr(ctx, "resolve_my_namespaces", _mine)
    import server.core.ch as chmod

    class _Raise(_CH):
        async def query_all(self, *a, **k):
            raise AssertionError("empty-scope request must not hit ClickHouse")

    monkeypatch.setattr(chmod, "get_client", lambda: _Raise())
    out = await h.handle_erasure_list(ErasureListInput(org="dev"))
    assert out.rows == []


class _Recorder(_CH):
    def __init__(self) -> None:
        super().__init__()
        self.sql = ""
        self.params: dict = {}

    async def query_all(self, sql, params=None, **k):
        self.queried = True
        if "loom.erasure_requests" in sql:
            self.sql, self.params = sql, dict(params or {})
        return []


async def _list(monkeypatch, auth, *, hidden=(), mine=()):
    import server.auth.context as ctx
    import server.core.ch as chmod
    from server.erasure.api.erasure import ErasureListInput
    from server.erasure.app import handlers as h

    monkeypatch.setattr(ctx, "current_auth", lambda: auth)

    async def _hidden(org):
        return list(hidden)

    async def _mine(org, subject=None):
        return list(mine)

    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(ctx, "resolve_my_namespaces", _mine)
    ch = _Recorder()
    monkeypatch.setattr(chmod, "get_client", lambda: ch)
    await h.handle_erasure_list(ErasureListInput(org="dev"))
    return ch


@pytest.mark.asyncio
async def test_an_org_admin_does_not_see_restricted_namespaces_it_cannot_read(monkeypatch):
    ch = await _list(monkeypatch, _auth("ops", ("*",), (Role.ORG_ADMIN,)), hidden=["vault"])
    assert "scope_value IN {hidden:Array(String)}" in ch.sql and ch.params["hidden"] == ["vault"]
    assert "scope_type = 'namespace' AND scope_value IN {nslist" not in ch.sql  # org-wide view


@pytest.mark.asyncio
async def test_an_org_admin_reading_by_its_reach_lists_no_saga_of_a_repository_it_cannot_read(
    monkeypatch,
):
    """Its reach covers no repository, so the namespace, session and speaker sagas of a
    repository it cannot read are left out as a hidden restricted namespace's are; an
    unread registry lists nothing. The repositories are read once for the request."""
    from unittest.mock import AsyncMock

    import server.auth.context as ctx

    repositories = AsyncMock(return_value=["code-closed"])
    monkeypatch.setattr(ctx, "repositories_hidden", repositories)
    own = _auth("ops", ("ops",), (Role.ORG_ADMIN,))
    ch = await _list(monkeypatch, own, hidden=["vault"])
    assert ch.params["hidden"] == ["code-closed", "vault"]
    assert ch.params["sp_hidden"] == ["code-closed", "vault"]
    repositories.return_value = ["*"]
    ch = await _list(monkeypatch, own, hidden=["vault"])
    assert ch.sql == ""  # no read


@pytest.mark.asyncio
async def test_a_scoped_token_never_gets_the_org_wide_view(monkeypatch):
    scoped = AuthInfo(
        subject="sa:bot",
        org="dev",
        namespaces=("mine",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=True,
        ns_roles=(("mine", "viewer"),),
    )
    ch = await _list(monkeypatch, scoped, mine=["mine"])
    assert "scope_type = 'namespace'" in ch.sql and ch.params["nslist"] == ["mine"]


def _session(namespace: str, session_id: str) -> str:
    return json.dumps({"namespace": namespace, "session_id": session_id}, sort_keys=True)


# (scope_type, scope_value, requester): a user saga, a namespace saga, bob's own session
# delete, a teammate's, and bob's in a restricted namespace the callers below cannot see.
_SAGAS = [
    ("user_id", "u1", "human:ops"),
    ("namespace", "mine", "human:ops"),
    ("session", _session("mine", "s1"), "human:bob"),
    ("session", _session("mine", "s2"), "human:carol"),
    ("session", _session("vault", "s3"), "human:bob"),
]


async def _listed(monkeypatch, auth, *, hidden=(), member=(), sagas=None) -> list[str]:
    """The scope values of `sagas` (`_SAGAS` by default) that `auth`'s erasure.list rows
    keep."""
    import server.auth.context as ctx
    from server.auth import sharing
    from server.erasure.app import handlers as h
    from tests.unit.clickhouse_local import LocalCH

    async def _hidden(org):
        return list(hidden)

    async def _member(org):
        return list(member)

    async def _readable(auth, org):
        return []

    monkeypatch.setattr(ctx, "current_auth", lambda: auth)
    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(ctx, "rollup_member_namespaces", _member)
    monkeypatch.setattr(sharing, "readable", _readable)
    where, params = await h._list_scope("dev")
    rows = await LocalCH().query_all(
        "SELECT scope_value FROM (SELECT tupleElement(s, 1) AS scope_type,"
        " tupleElement(s, 2) AS scope_value, tupleElement(s, 3) AS requester"
        " FROM (SELECT arrayJoin({sagas:Array(Tuple(String, String, String))}) AS s))"
        f" WHERE 1 {where}",
        {**params, "sagas": sagas or _SAGAS},
    )
    return sorted(r["scope_value"] for r in rows)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_list_hides_session_sagas_of_hidden_restricted_namespaces(monkeypatch):
    org_admin = _auth("ops", ("*",), (Role.ORG_ADMIN,))
    listed = await _listed(monkeypatch, org_admin, hidden=["vault"])
    assert listed == sorted(["u1", "mine", _session("mine", "s1"), _session("mine", "s2")])


def _named(*namespaces: str) -> str:
    """A namespace-list scope as the ledger holds it."""
    return json.dumps({"namespaces": list(namespaces), "external": False})


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_list_hides_namespace_list_sagas_naming_a_hidden_namespace(monkeypatch):
    """A namespace-list saga, a platform admin's say, that names a namespace hidden from
    the org admin is not listed to it: its scope would name the namespace. A platform
    admin without the namespace's grant is decided the same way, its own saga included,
    as for a namespace saga."""
    sagas = [
        ("namespace_list", _named("mine"), "human:ops"),
        ("namespace_list", _named("mine", "vault"), "human:root"),
    ]
    for caller in (
        _auth("ops", ("*",), (Role.ORG_ADMIN,)),
        _auth("root", ("*",), (Role.PLATFORM_ADMIN,)),
    ):
        listed = await _listed(monkeypatch, caller, hidden=["vault"], sagas=sagas)
        assert listed == [_named("mine")], caller.subject


def _status_row(*namespaces: str) -> dict[str, str]:
    """A namespace-list saga's ledger row, a platform admin's."""
    return {
        "org": "dev",
        "scope_type": "namespace_list",
        "scope_value": _named(*namespaces),
        "requester": "human:root",
    }


# An org admin whose claim names no repository: its reach covers none of them.
_OPS = _auth("ops", ("personal",), (Role.ORG_ADMIN,))


@pytest.fixture
def classified(monkeypatch):
    """`vault` and `board` are restricted in `dev`, `code-vault` a restricted repository of
    it, `code-private` a standard one no claim names and `code-open` an org-readable one; no
    grant names anyone, and the repository registry holds no row. Returns the restricted
    set's read."""
    from unittest.mock import AsyncMock

    from server.auth import authz
    from server.code.app.index import repo_registry
    from server.code.domain.index import repos
    from server.core import grant_cache
    from server.identity.app import namespace_classification as classification
    from tests.unit.code_fixtures import repo_config

    entries = [
        repo_config(org="dev", namespace="code-vault", repo="o/vault", classification="restricted"),
        repo_config(org="dev", namespace="code-private", repo="o/private", org_readable=False),
        repo_config(org="dev", namespace="code-open", repo="o/open", org_readable=True),
    ]
    by_name = {(e.org, e.namespace): e for e in entries}
    monkeypatch.setattr(repos, "config_entry", lambda org, ns: by_name.get((org, ns)))
    monkeypatch.setattr(repos, "config_entries", lambda: entries)
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    restricted = AsyncMock(return_value=frozenset({"vault", "board"}))
    monkeypatch.setattr(classification, "restricted_set", restricted)
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=None))
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=None))
    monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=grant_cache.GrantMap({})))
    monkeypatch.setattr(repo_registry, "registered", AsyncMock(return_value=False))
    monkeypatch.setattr(repo_registry, "registered_namespaces", AsyncMock(return_value=frozenset()))
    return restricted


async def _decided(row) -> tuple[bool, bool]:
    """(served, marked the server's) of one erasure.status read of `row`, in a request of
    its own that reads the repository registry once, as `handle_erasure_status` does."""
    from server.auth import fail_closed
    from server.auth.directory import repositories_read_once
    from server.core import request_work
    from server.erasure.app import handlers as h

    request_work.begin()
    with repositories_read_once():
        served = await h._authorize_status_read(row)
    return served, fail_closed.answered_unverified()


@pytest.mark.asyncio
async def test_a_namespace_list_saga_naming_a_hidden_namespace_is_not_served_by_id(
    monkeypatch, classified
):
    """erasure.status serves a namespace-list saga to an org admin, a platform admin or a
    member's flat token only where it names no restricted namespace the restricted gate
    does not admit it to, and none whose scope does not parse. A platform admin reads a
    restricted repository without a grant, as every org-wide read of it does."""
    import server.auth.context as ctx

    for auth in (
        _auth("ops", ("*",), (Role.ORG_ADMIN,)),
        _auth("root", ("personal",), (Role.PLATFORM_ADMIN,)),
        _auth("bob", ("mine",), (Role.VIEWER,)),
    ):
        monkeypatch.setattr(ctx, "current_auth", lambda auth=auth: auth)
        assert (await _decided(_status_row("mine")))[0], auth.subject
        assert not (await _decided(_status_row("mine", "vault")))[0], auth.subject
        repository = (await _decided(_status_row("mine", "code-vault")))[0]
        assert repository is (auth.subject == "root"), auth.subject
    assert not (await _decided({**_status_row("mine"), "scope_value": "not json"}))[0]


@pytest.mark.asyncio
async def test_a_member_is_served_a_namespace_list_saga_only_where_it_reads_every_name(
    monkeypatch, classified
):
    """A flat token without the org-wide view reads a namespace-list saga by id only where
    its claim or a grant lets it read every name, as for the namespace sagas it reads."""
    import server.auth.context as ctx

    monkeypatch.setattr(ctx, "current_auth", lambda: _auth("bob", ("mine",), (Role.VIEWER,)))
    assert await _decided(_status_row("mine")) == (True, False)
    assert await _decided(_status_row("other")) == (False, False)
    assert await _decided(_status_row("mine", "other")) == (False, False)


@pytest.mark.asyncio
async def test_a_namespace_list_status_that_could_not_be_decided_is_the_servers(
    monkeypatch, classified
):
    """A saga refused because a named namespace's grant or the restricted set could not be
    read marks the request the server's; one refused for sure, or served, does not. Every
    name is read, so a name refused for sure refuses unmarked before or after one that
    could not be decided."""
    import server.auth.context as ctx
    from server.auth import authz
    from server.auth.directory import ClassificationUnavailable

    monkeypatch.setattr(ctx, "current_auth", lambda: _auth("ops", ("*",), (Role.ORG_ADMIN,)))
    assert await _decided(_status_row("mine", "vault")) == (False, False)
    assert await _decided(_status_row("mine")) == (True, False)

    async def verdict(auth, role, org, namespace, **_):
        return None if namespace == "vault" else False

    monkeypatch.setattr(authz, "restricted_verdict", verdict)
    assert await _decided(_status_row("mine", "vault")) == (False, True)
    assert await _decided(_status_row("vault", "board")) == (False, False)
    assert await _decided(_status_row("board", "vault")) == (False, False)
    classified.side_effect = ClassificationUnavailable("down")
    assert await _decided(_status_row("mine")) == (False, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", BACKEND_NOT_NOW)
async def test_an_unread_grant_map_leaves_a_sure_status_refusal_unmarked(
    monkeypatch, classified, error
):
    """A repository whose grant map could not be read, whatever the backend's failure, is
    undecided, never a 503 or 504 that would tell the caller the id exists: beside a
    restricted name refused for sure, either order, the saga is refused unmarked, and alone
    it is refused as the server's."""
    from unittest.mock import AsyncMock

    import server.auth.context as ctx
    from server.core import grant_cache

    unread = AsyncMock(side_effect=error("grants could not be read"))
    monkeypatch.setattr(grant_cache, "grant_map", unread)
    monkeypatch.setattr(ctx, "current_auth", lambda: _OPS)
    assert await _decided(_status_row("code-private", "board")) == (False, False)
    assert await _decided(_status_row("board", "code-private")) == (False, False)
    assert await _decided(_status_row("code-private", "mine")) == (False, True)
    unread.assert_awaited()


_NAMES = [
    ("mine",),
    ("mine", "vault"),
    ("mine", "code-vault"),
    ("mine", "code-private"),
    ("code-private", "code-vault"),
]


def _viewers() -> list[tuple[str, AuthInfo, object, list[tuple[str, ...]]]]:
    """(label, token, its subject's grant map, the lists of `_NAMES` whose namespace-list
    saga erasure.status serves it) for a caller with the org-wide view: an org admin whose
    reach covers no repository; one with a `*` claim, which reads every repository but one
    it also names while its grant there is gone (`authz.claim_cap`); and a platform admin,
    which also reads a restricted repository, its named claim capped or not."""
    from server.core import grant_cache

    none = grant_cache.GrantMap({})
    # The subject held a grant on `code-private` that is no longer live.
    capped = grant_cache.GrantMap({"code-private": 0})
    star = _auth("ops", ("*",), (Role.ORG_ADMIN,))
    star_capped = _auth("ops", ("*", "code-private"), (Role.ORG_ADMIN,))
    every = [n for n in _NAMES if "vault" not in n]
    return [
        ("ops", _OPS, none, [("mine",)]),
        ("ops-star", star, none, [("mine",), ("mine", "code-private")]),
        ("ops-star-capped", star_capped, capped, [("mine",)]),
        ("root", _auth("root", ("personal",), (Role.PLATFORM_ADMIN,)), none, every),
        ("root-capped", _auth("root", ("code-private",), (Role.PLATFORM_ADMIN,)), capped, every),
    ]


@pytest.mark.asyncio
async def test_a_namespace_list_saga_is_served_where_every_namespace_scope_shows_it(
    monkeypatch, classified
):
    """erasure.status serves each caller of `_viewers` the namespace-list sagas it lists,
    and leaves out a repository exactly where `every_namespace_scope` does."""
    from unittest.mock import AsyncMock

    import server.auth.context as ctx
    from server.auth import sharing
    from server.auth.directory import repositories_read_once
    from server.core import grant_cache

    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=[]))
    for label, auth, grants, expected in _viewers():
        monkeypatch.setattr(ctx, "current_auth", lambda auth=auth: auth)
        monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=grants))
        served = [n for n in _NAMES if (await _decided(_status_row(*n)))[0]]
        assert served == expected, label
        with repositories_read_once():
            rollup = await ctx.every_namespace_scope("dev")
        assert ("code-private" in rollup.hidden) is (("mine", "code-private") not in served), label


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_namespace_list_saga_is_listed_exactly_when_its_status_is_served(
    monkeypatch, classified
):
    """On the same reads, erasure.list keeps a namespace-list saga for each caller of
    `_viewers` exactly when erasure.status serves it. (A member's flat token lists no
    namespace-list saga, though it is served one by id that names only namespaces it
    reads.)"""
    from unittest.mock import AsyncMock

    import server.auth.context as ctx
    from server.auth import sharing
    from server.auth.directory import repositories_read_once
    from server.core import grant_cache
    from server.erasure.app import handlers as h
    from tests.unit.clickhouse_local import LocalCH

    sagas = [("namespace_list", _named(*n), "human:root") for n in _NAMES]
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=[]))
    for label, auth, grants, expected in _viewers():
        monkeypatch.setattr(ctx, "current_auth", lambda auth=auth: auth)
        monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=grants))
        with repositories_read_once():
            scope = await h._list_scope("dev")
        assert scope is not None, label
        where, params = scope
        rows = await LocalCH().query_all(
            "SELECT scope_value FROM (SELECT tupleElement(s, 1) AS scope_type,"
            " tupleElement(s, 2) AS scope_value, tupleElement(s, 3) AS requester"
            " FROM (SELECT arrayJoin({sagas:Array(Tuple(String, String, String))}) AS s))"
            f" WHERE 1 {where}",
            {**params, "sagas": sagas},
        )
        assert sorted(r["scope_value"] for r in rows) == sorted(_named(*n) for n in expected), label


@pytest.mark.asyncio
async def test_a_star_claim_reads_the_registry_only_for_a_named_claim_whose_grant_is_gone(
    monkeypatch, classified
):
    """An org-wide read by a `*` claim leaves out only a repository it names whose grant is
    not live, so only such a name is looked up in the repository registry: a bare `*`, and
    a claim whose named grant is live or was never held, read no registry and keep their
    answer while it is down; one naming a namespace whose grant is gone answers `["*"]`."""
    from unittest.mock import AsyncMock

    import server.auth.context as ctx
    from server.auth.directory import ClassificationUnavailable
    from server.core import grant_cache

    real = ctx.directory()
    asked: list[str] = []

    class _Down:
        def __getattr__(self, name):
            return getattr(real, name)

        async def is_repository(self, org, namespace, **_):
            asked.append(namespace)
            raise ClassificationUnavailable("down")

        async def repositories(self, org):
            asked.append("*")
            raise ClassificationUnavailable("down")

    monkeypatch.setattr(ctx, "directory", lambda: _Down())
    for claim, ranks, down in (
        (("*",), {}, False),
        (("*", "mine"), {"mine": 1}, False),
        (("*", "mine"), {}, False),
        (("*", "mine", "code-private"), {"mine": 1, "code-private": 0}, True),
    ):
        asked.clear()
        monkeypatch.setattr(ctx, "current_auth", lambda c=claim: _auth("ops", c, (Role.ORG_ADMIN,)))
        monkeypatch.setattr(
            grant_cache, "grant_map", AsyncMock(return_value=grant_cache.GrantMap(ranks))
        )
        assert (await ctx.org_wide_read_hidden("dev") == ["*"]) is down, claim
        assert asked == (["code-private"] if down else []), claim


def _delegated(*namespaces: str) -> AuthInfo:
    """A flat admin token that `human:carol` made: it reads only where she holds a live
    grant (`authz._check_delegated`)."""
    return AuthInfo(
        subject="bot",
        org="dev",
        namespaces=namespaces,
        roles=(Role.ADMIN,),
        is_service_account=False,
        creator="human:carol",
    )


def _creator_holds(monkeypatch, *namespaces: str) -> None:
    """`human:carol` holds a live viewer grant on `namespaces` alone."""
    from server.core import grant_cache

    async def maps(org, subject):
        return grant_cache.GrantMap(
            dict.fromkeys(namespaces, 1) if subject == "human:carol" else {}
        )

    monkeypatch.setattr(grant_cache, "grant_map", maps)


@pytest.mark.asyncio
async def test_a_delegated_star_token_is_served_a_repository_only_through_its_creator(
    monkeypatch, classified
):
    """A `*` claim spares a delegated token no namespace: erasure.status serves it a
    namespace-list saga naming `mine` only while its creator holds a grant there, one
    naming `code-private` too only while the creator holds a grant on both, and one naming
    `code-open` by its org-wide readability, as the gate admits them. The restricted
    `code-vault` is refused, and a creator's grant map that cannot be read refuses as the
    server's."""
    from unittest.mock import AsyncMock

    import server.auth.context as ctx
    from server.auth import delegation
    from server.core import grant_cache
    from server.core.errors import BackendUnavailableError

    monkeypatch.setattr(ctx, "current_auth", lambda: _delegated("*"))
    monkeypatch.setattr(delegation, "creator_account_active", AsyncMock(return_value=True))
    assert await _decided(_status_row("mine")) == (False, False)
    _creator_holds(monkeypatch, "mine")
    assert (await _decided(_status_row("mine")))[0]
    assert (await _decided(_status_row("mine", "code-open")))[0]
    assert await _decided(_status_row("mine", "code-private")) == (False, False)
    assert await _decided(_status_row("mine", "code-vault")) == (False, False)
    _creator_holds(monkeypatch, "mine", "code-private")
    assert (await _decided(_status_row("mine", "code-private")))[0]
    unread = AsyncMock(side_effect=BackendUnavailableError("grants could not be read"))
    monkeypatch.setattr(grant_cache, "grant_map", unread)
    assert await _decided(_status_row("mine", "code-private")) == (False, True)


@pytest.mark.asyncio
async def test_a_delegated_star_token_lists_the_sagas_of_its_creators_namespaces(
    monkeypatch, classified
):
    """erasure.list reads a delegated token's namespaces as the gate admits them, through
    its creator's live grants, whatever its `*` claim: the namespace sagas of `mine`, the
    one its creator holds a grant on, never every namespace's."""
    from unittest.mock import AsyncMock

    import server.auth.context as ctx
    from server.auth import aliases, delegation
    from server.erasure.app import handlers as h

    monkeypatch.setattr(ctx, "current_auth", lambda: _delegated("*"))
    monkeypatch.setattr(delegation, "creator_account_active", AsyncMock(return_value=True))
    monkeypatch.setattr(aliases, "subject_aliases", AsyncMock(return_value=["human:carol"]))
    monkeypatch.setattr(ctx, "_granted_namespaces", AsyncMock(return_value={"mine"}))
    _creator_holds(monkeypatch, "mine")
    scope = await h._list_scope("dev")
    assert scope is not None
    where, params = scope
    assert params["nslist"] == ["mine"]
    assert "scope_type = 'namespace' AND scope_value IN {nslist:Array(String)}" in where


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_requester_lists_own_session_deletes(monkeypatch):
    """A member sees the namespace sagas and its own session deletes of the namespaces it
    reads, never a teammate's nor a user saga; a namespace-wildcard token the same, minus
    hidden ones."""
    own = sorted(["mine", _session("mine", "s1")])
    member = _auth("bob", ("mine",), (Role.VIEWER,))
    assert await _listed(monkeypatch, member, member=["mine"]) == own
    wildcard = _auth("bob", ("*",), (Role.VIEWER,))
    assert await _listed(monkeypatch, wildcard, hidden=["vault"]) == own


def _rows_ch(monkeypatch, seen: list[str] | None = None) -> None:
    import server.core.ch as chmod

    class _Rows(_CH):
        async def query_all(self, sql, *a, **k):
            if seen is not None:
                seen.append(sql)
            return []

    monkeypatch.setattr(chmod, "get_client", lambda: _Rows())


@pytest.mark.asyncio
async def test_a_person_cursor_fits_only_that_persons_list(monkeypatch) -> None:
    """A cursor issued for one email's list is refused on another's; a cursor of a list
    without an email keeps the scope it always had, so an older build's cursor reads on."""
    from datetime import UTC, datetime

    import server.auth.context as ctx
    from server.core.cursors import encode_bound_cursor
    from server.core.errors import ValidationError
    from server.erasure.api.erasure import ErasureListInput
    from server.erasure.app import handlers as h
    from server.erasure.domain.person_hash import person_hash

    monkeypatch.setattr(ctx, "current_auth", lambda: None)
    _rows_ch(monkeypatch)
    at = datetime(2026, 5, 1, tzinfo=UTC)
    ana = person_hash("dev", "email", "ana@acme.com")
    issued = encode_bound_cursor(("erasure.list", "dev", "", ana), at, "x")
    ok = ErasureListInput(org="dev", person_email="Ana@Acme.com", cursor=issued)
    assert (await h.handle_erasure_list(ok)).rows == []
    other = ErasureListInput(org="dev", person_email="ben@acme.com", cursor=issued)
    with pytest.raises(ValidationError):
        await h.handle_erasure_list(other)
    plain = encode_bound_cursor(("erasure.list", "dev", ""), at, "x")
    assert (await h.handle_erasure_list(ErasureListInput(org="dev", cursor=plain))).rows == []
    with pytest.raises(ValidationError):
        await h.handle_erasure_list(ErasureListInput(org="dev", cursor=issued))


@pytest.mark.asyncio
async def test_a_person_list_reads_the_admin_namespaces_once(monkeypatch) -> None:
    """A namespace admin's person list reuses the admin namespaces its scope read."""
    import server.auth.context as ctx
    from server.erasure.api.erasure import ErasureListInput
    from server.erasure.app import handlers as h

    monkeypatch.setattr(ctx, "current_auth", lambda: _auth("ana", ("eng",), (Role.ADMIN,)))

    async def _members(org):
        return ["eng"]

    async def _hidden(org):
        return []

    reads: list[str] = []

    async def _admins(org):
        reads.append(org)
        return ["eng"]

    async def _view(auth, org, hidden, params):
        return ""

    monkeypatch.setattr(ctx, "rollup_member_namespaces", _members)
    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(h, "_admin_namespaces", _admins)
    monkeypatch.setattr(h, "_speaker_view", _view)
    seen: list[str] = []
    _rows_ch(monkeypatch, seen)
    out = await h.handle_erasure_list(ErasureListInput(org="dev", person_email="ana@acme.com"))
    assert out.rows == []
    assert reads == ["dev"]
    assert seen and "{person:String}" in seen[0]


# ---- speaker sagas: listed exactly when erasure.status serves them ----

_COL_READ = "col-team"  # a collection every caller below may read
_COL_OTHER = "col-board"  # one none of them may
# A speaker saga's stored scope per namespace set; R is restricted and hidden from every
# caller below, and the repositories are the `classified` fixture's. The last is a scope
# that does not parse.
_SPEAKER_SCOPES = [
    ["A"],
    ["B"],
    ["A", "R"],
    ["A", "B"],
    ["A", _COL_READ],
    ["A", _COL_OTHER],
    ["A", "code-private"],
    ["A", "code-open"],
    None,
]
_SPEAKER_CALLERS = {
    "org_admin": (_auth("ops", ("*",), (Role.ORG_ADMIN,)), set(), []),
    "platform_admin": (_auth("root", ("*",), (Role.PLATFORM_ADMIN,)), set(), []),
    "wildcard_admin": (_auth("svc", ("*",), (Role.ADMIN,)), {"A", "B", _COL_READ}, []),
    "admin_of_a": (_auth("ana", ("A",), (Role.ADMIN,)), {"A"}, ["A"]),
    "admin_of_a_and_b": (
        AuthInfo(
            subject="sa:bot",
            org="dev",
            namespaces=("A", "B"),
            roles=(Role.ADMIN,),
            is_service_account=True,
            ns_roles=(("A", "admin"), ("B", "admin")),
        ),
        {"A", "B"},
        ["A", "B"],
    ),
    "viewer_of_a": (_auth("vic", ("A",), (Role.VIEWER,)), set(), ["A"]),
    # Its creator administers A alone, and holds no grant on a repository.
    "delegated_star": (_delegated("*"), {"A"}, ["A"]),
}


def _speaker_value(namespaces: list[str] | None) -> str:
    from tests.unit import speaker_world as sw

    if namespaces is None:
        return '{"v": 2, "namespaces": '
    return sw.stored(sw.request(namespaces=namespaces))


def _speaker_world(monkeypatch, who: str) -> None:
    from unittest.mock import AsyncMock

    import server.auth.context as ctx
    from server.auth import authz, delegation, sharing

    auth, admin_of, member = _SPEAKER_CALLERS[who]

    async def _hidden(org):
        return ["R"]

    async def _member(org):
        return list(member)

    async def _readable(auth, org):
        return [_COL_READ]

    async def _row_in_scope(org, ns, role, **_k):
        assert role is Role.ADMIN
        return ns in admin_of

    monkeypatch.setattr(ctx, "current_auth", lambda: auth)
    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(ctx, "rollup_member_namespaces", _member)
    monkeypatch.setattr(sharing, "readable", _readable)
    monkeypatch.setattr(authz, "row_in_scope", _row_in_scope)
    monkeypatch.setattr(delegation, "creator_account_active", AsyncMock(return_value=True))


async def _served(namespaces: list[str] | None) -> bool:
    from server.erasure.app import handlers as h

    row = {"org": "dev", "scope_type": "speaker", "scope_value": _speaker_value(namespaces)}
    return await h._authorize_status_read(row)


# What erasure.status serves each caller, per scope of `_SPEAKER_SCOPES`: an org-wide admin
# by its view alone (R hidden, the unreadable collection refused, a platform admin reads
# every collection), an admin of a scope namespace when its view reaches all of them. A
# view leaves out a repository the gate does not admit the caller to; only a `*` claim that
# is not delegated reads `code-private` unasked.
_SERVED = {
    "org_admin": [True, True, False, True, True, False, True, True, True],
    "platform_admin": [True, True, False, True, True, True, True, True, True],
    "wildcard_admin": [True, True, False, True, True, False, True, True, False],
    "admin_of_a": [True, False, False, True, True, False, False, True, False],
    "admin_of_a_and_b": [True, True, False, True, True, False, False, True, False],
    "viewer_of_a": [False, False, False, False, False, False, False, False, False],
    "delegated_star": [True, False, False, True, True, False, False, True, False],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("who", sorted(_SPEAKER_CALLERS))
async def test_the_status_of_a_speaker_saga_is_served_by_saga_visible(
    monkeypatch, classified, who
) -> None:
    _speaker_world(monkeypatch, who)
    assert [await _served(ns) for ns in _SPEAKER_SCOPES] == _SERVED[who]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize("who", sorted(_SPEAKER_CALLERS))
async def test_a_speaker_saga_is_listed_exactly_when_its_status_is_served(
    monkeypatch, classified, who
) -> None:
    """`_list_scope`'s SQL is `saga_visible`'s set form: a saga is listed to a caller
    exactly when erasure.status serves it to them."""
    from server.erasure.app import handlers as h
    from tests.unit.clickhouse_local import LocalCH

    _speaker_world(monkeypatch, who)
    sagas = [("speaker", _speaker_value(ns), "human:ops") for ns in _SPEAKER_SCOPES]
    scope = await h._list_scope("dev")
    listed: set[str] = set()
    if scope is not None:
        where, params = scope
        rows = await LocalCH().query_all(
            "SELECT scope_value FROM (SELECT tupleElement(s, 1) AS scope_type,"
            " tupleElement(s, 2) AS scope_value, tupleElement(s, 3) AS requester"
            " FROM (SELECT arrayJoin({sagas:Array(Tuple(String, String, String))}) AS s))"
            f" WHERE 1 {where}",
            {**params, "sagas": sagas},
        )
        listed = {r["scope_value"] for r in rows}
    assert [v in listed for _, v, _ in sagas] == _SERVED[who]


@pytest.mark.asyncio
async def test_a_speaker_saga_naming_a_hidden_namespace_or_unreadable_collection_is_not_listed(
    monkeypatch, classified
) -> None:
    """Without clickhouse-local: the list binds the caller's hidden namespaces, the
    repositories the gate does not admit it to among them, and its readable collections to
    the speaker terms, for an org admin and a namespace admin alike."""
    from server.erasure.app import handlers as h

    repositories = ["R", "code-private", "code-vault"]
    for who, hidden in (
        ("org_admin", ["R"]),
        ("admin_of_a", repositories),
        ("delegated_star", repositories),
    ):
        _speaker_world(monkeypatch, who)
        where, params = await h._list_scope("dev")
        assert "{sp_hidden:Array(String)}" in where and params["sp_hidden"] == hidden, who
        assert params["sp_col_readable"] == [_COL_READ] and params["sp_col_prefix"] == "col-"
    _speaker_world(monkeypatch, "platform_admin")
    where, params = await h._list_scope("dev")
    assert params["sp_hidden"] == ["R"] and "sp_col_readable" not in params


@pytest.mark.asyncio
async def test_a_namespace_admin_lists_no_speaker_saga_while_its_repositories_are_unread(
    monkeypatch, classified
) -> None:
    """While the repositories hidden from a namespace admin cannot be told, the list's
    member branch drops its speaker term rather than bind `*` as a hidden name, as
    erasure.status refuses every speaker saga then; its namespace sagas stay listed."""
    from unittest.mock import AsyncMock

    import server.auth.context as ctx
    from server.erasure.app import handlers as h

    _speaker_world(monkeypatch, "admin_of_a")
    monkeypatch.setattr(ctx, "repositories_hidden", AsyncMock(return_value=["*"]))
    where, params = await h._list_scope("dev")
    assert "scope_type = 'speaker'" not in where and "sp_hidden" not in params
    assert "scope_value IN {nslist:Array(String)}" in where and params["nslist"] == ["A"]
    assert not await _served(["A"])


@pytest.mark.asyncio
@pytest.mark.parametrize("error", BACKEND_NOT_NOW)
@pytest.mark.parametrize(
    ("scope_type", "scope_value"), [("namespace", "mine"), ("session", _session("mine", "s1"))]
)
async def test_a_namespace_or_session_status_whose_check_fails_is_refused_as_the_servers(
    monkeypatch, error, scope_type, scope_value
) -> None:
    """A namespace or session saga whose row check meets a backend failure (the repository
    registry, a SCIM read, a collection's grants) is refused as the server's, never a 503
    or 504 that would tell the id exists."""
    from unittest.mock import AsyncMock

    import server.auth.context as ctx
    from server.auth import authz

    monkeypatch.setattr(ctx, "current_auth", lambda: _OPS)
    failing = AsyncMock(side_effect=error("the repository registry could not be read"))
    monkeypatch.setattr(authz, "check_authorized", failing)
    row = {"org": "dev", "scope_type": scope_type, "scope_value": scope_value}
    for requester in ("human:root", "human:ops"):
        assert await _decided({**row, "requester": requester}) == (False, True), requester
    failing.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", BACKEND_NOT_NOW)
async def test_a_speaker_status_whose_grant_map_is_unread_is_refused_as_the_servers(
    monkeypatch, classified, error
) -> None:
    """A speaker saga whose view cannot be read, a grant map among its repositories
    unread whatever the backend's failure, is refused as the server's, as a
    namespace-list saga's is, never a 503 or 504 that would tell the id exists."""
    from unittest.mock import AsyncMock

    from server.core import grant_cache

    unread = AsyncMock(side_effect=error("grants could not be read"))
    for who in ("admin_of_a", "delegated_star"):
        _speaker_world(monkeypatch, who)
        monkeypatch.setattr(grant_cache, "grant_map", unread)
        row = {"org": "dev", "scope_type": "speaker", "scope_value": _speaker_value(["A"])}
        assert await _decided(row) == (False, True), who
    unread.assert_awaited()


@pytest.mark.asyncio
async def test_an_org_admins_user_and_speaker_sagas_keep_their_reads(monkeypatch) -> None:
    """A user or speaker erasure reaches a repository outside the org admin's reach, where
    a namespace erasure there is refused at the request: the user saga names no namespace
    and is read, and a speaker saga naming that repository stays hidden in
    erasure.status and erasure.list, as every read of the repository is."""
    from unittest.mock import AsyncMock

    import server.auth.context as ctx
    from server.erasure.app import handlers as h

    _speaker_world(monkeypatch, "org_admin")
    own = _auth("ops", ("ops",), (Role.ORG_ADMIN,))
    monkeypatch.setattr(ctx, "current_auth", lambda: own)
    monkeypatch.setattr(ctx, "repositories_hidden", AsyncMock(return_value=["code-closed"]))
    user = {"org": "dev", "scope_type": "user_id", "scope_value": "u-1"}
    assert await h._authorize_status_read(user)
    assert await _served(["A"]) and not await _served(["A", "code-closed"])
    where, params = await h._list_scope("dev")
    assert "{sp_hidden:Array(String)}" in where and params["sp_hidden"] == ["R", "code-closed"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_list_hides_the_sagas_of_more_hidden_namespaces_than_one_parameter_carries(
    monkeypatch,
):
    """1,100 hidden names, longer together than one parameter may be: the scope binds
    them, for the namespace and session terms and for the speaker term, in parameters
    that each fit and together hold every name once, and the fragment leaves out the
    namespace saga, the session saga and the speaker saga of the first hidden name and of
    the last, keeping those of a readable namespace. Fails when a list is bound whole,
    and when a term reads part of it."""
    from server.core.ch_params import fits
    from server.erasure.app import handlers as h

    many = [f"r{i:063d}" for i in range(1100)]
    kept = [
        ("namespace", "mine", "human:ops"),
        ("session", _session("mine", "s1"), "human:bob"),
        ("speaker", _speaker_value(["mine"]), "human:ops"),
    ]
    sagas = list(kept)
    for name in (many[0], many[-1]):
        sagas += [
            ("namespace", name, "human:ops"),
            ("session", _session(name, "s9"), "human:bob"),
            ("speaker", _speaker_value(["mine", name]), "human:ops"),
        ]
    org_admin = _auth("ops", ("*",), (Role.ORG_ADMIN,))
    listed = await _listed(monkeypatch, org_admin, hidden=many, sagas=sagas)
    assert listed == sorted(value for _, value, _ in kept)

    _, params = await h._list_scope("dev")
    assert not fits(many)
    for name in ("hidden", "sp_hidden"):
        assert [key for key in params if key.startswith(name)] == [name, f"{name}_1"]
        bound = [params[name], params[f"{name}_1"]]
        assert all(fits(part) for part in bound)
        assert [n for part in bound for n in part] == many
