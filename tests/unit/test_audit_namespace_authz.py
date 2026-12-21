"""Audit-list namespace scoping: a named namespace takes the same gate a read
of it would (`row_in_scope`), so a non-member, a collection the caller holds no
grant on and a delegated token whose creator is gone all get an empty page —
while wildcard/operator tokens and grantees still read.

audit.list sets skip_namespace_authz=True (so the org-wide namespace=None
fan-out works), so the handler is the only thing standing between a caller and
a foreign namespace's audit trail. CH-free, but for the tests of the erasure rows filed
under `-`, which run the handler's filter in clickhouse-local.
"""

from __future__ import annotations

import pytest

from server.auth.jwt import AuthInfo
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE


def _auth(subject: str, namespaces: tuple[str, ...], roles: tuple[Role, ...]) -> AuthInfo:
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


class _Capture(_CH):
    """The last statement `audit.list` ran, and its parameters."""

    def __init__(self) -> None:
        super().__init__()
        self.params: dict = {}
        self.sql = ""

    async def query_all(self, sql, params=None, **k):
        self.sql, self.params = sql, dict(params or {})
        return []


@pytest.fixture()
def member_of_own_ns(monkeypatch) -> _Capture:
    """`own-ns` is what the caller's claim and grants reach: no grant, no cap, no hidden
    restricted namespace. Returns the client the handler reads through."""
    import server.auth.authz as authz
    import server.auth.context as ctx
    from server.insights.app import audit as h

    async def _mine(org, subject=None):
        return ["own-ns"]

    async def _none(*a, **k):
        return None

    async def _hidden(org):
        return []

    monkeypatch.setattr(ctx, "resolve_my_namespaces", _mine)
    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(authz, "claim_cap", _none)
    monkeypatch.setattr(authz, "grant_role_for", _none)
    ch = _Capture()
    monkeypatch.setattr(h, "get_client", lambda: ch)
    return ch


@pytest.mark.asyncio
async def test_non_admin_cannot_read_foreign_namespace(monkeypatch) -> None:
    import server.auth.context as ctx
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as h

    monkeypatch.setattr(ctx, "current_auth", lambda: _auth("bob", ("bobs-ns",), (Role.VIEWER,)))

    async def _mine(org, subject=None):
        return ["bobs-ns"]  # not the requested namespace

    monkeypatch.setattr(ctx, "resolve_my_namespaces", _mine)

    class _Raise(_CH):
        async def query_all(self, *a, **k):
            raise AssertionError("denied request must not hit ClickHouse")

    monkeypatch.setattr(h, "get_client", lambda: _Raise())
    out = await h.handle_audit_list(AuditListInput(org="dev", namespace="team-private-096049"))
    assert out.rows == []


@pytest.mark.asyncio
async def test_org_admin_is_not_blocked(monkeypatch) -> None:
    import server.auth.context as ctx
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as h

    monkeypatch.setattr(ctx, "current_auth", lambda: _auth("ops", ("*",), (Role.ORG_ADMIN,)))
    ch = _CH()
    monkeypatch.setattr(h, "get_client", lambda: ch)
    await h.handle_audit_list(AuditListInput(org="dev", namespace="team-private-096049"))
    assert ch.queried is True


class _Raise(_CH):
    async def query_all(self, *a, **k):
        raise AssertionError("a refused namespace must not hit ClickHouse")


@pytest.mark.parametrize(
    "roles",
    [(Role.ADMIN, Role.WRITER), (Role.ORG_ADMIN,)],
    ids=["wildcard-token", "org-admin"],
)
@pytest.mark.parametrize("namespace", ["col-hr", "col-me-bob"])
@pytest.mark.asyncio
async def test_a_collection_without_a_grant_is_hidden_when_named(
    monkeypatch, roles, namespace
) -> None:
    """A collection, an end user's personal one included, is reached only through
    its grants: neither a `*` token nor an org admin reads its audit trail by
    naming it, as the org-wide branch leaves it out."""
    import server.auth.context as ctx
    import server.auth.sharing as sharing
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as h

    monkeypatch.setattr(ctx, "current_auth", lambda: _auth("svc", ("*",), roles))

    async def _no_role(auth, org, ns):
        return None

    monkeypatch.setattr(sharing, "role", _no_role)
    monkeypatch.setattr(h, "get_client", lambda: _Raise())
    out = await h.handle_audit_list(AuditListInput(org="dev", namespace=namespace))
    assert out.rows == [] and out.next_cursor is None


@pytest.mark.asyncio
async def test_a_delegated_token_of_a_disabled_creator_is_refused(monkeypatch) -> None:
    """A delegated token stops with its creator's account, here as at the gate."""
    import server.auth.context as ctx
    import server.auth.delegation as delegation
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as h

    delegated = AuthInfo(
        subject="sa:bot",
        org="dev",
        namespaces=("*",),
        roles=(Role.VIEWER,),
        is_service_account=True,
        creator="alice",
    )
    monkeypatch.setattr(ctx, "current_auth", lambda: delegated)

    async def _inactive(org, creator):
        return False

    monkeypatch.setattr(delegation, "creator_account_active", _inactive)
    monkeypatch.setattr(h, "get_client", lambda: _Raise())
    out = await h.handle_audit_list(AuditListInput(org="dev", namespace="any-ns"))
    assert out.rows == [] and out.next_cursor is None


@pytest.mark.asyncio
async def test_wildcard_token_is_not_blocked(monkeypatch) -> None:
    """A `*`-namespace token (operator tooling / the integration
    harness) must pass — resolve_my_namespaces strips `*`, so the check has to
    fall back to can_access, which honours the wildcard."""
    import server.auth.context as ctx
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as h

    monkeypatch.setattr(
        ctx, "current_auth", lambda: _auth("svc", ("*",), (Role.ADMIN, Role.WRITER))
    )

    async def _mine(org, subject=None):
        return []  # `*` is stripped → empty; can_access must carry it

    monkeypatch.setattr(ctx, "resolve_my_namespaces", _mine)
    ch = _CH()
    monkeypatch.setattr(h, "get_client", lambda: ch)
    out = await h.handle_audit_list(AuditListInput(org="dev", namespace="any-ns"))
    assert ch.queried is True
    assert out.rows == []


def _note_access(monkeypatch) -> list[tuple[str, str, str]]:
    """(namespace, op, transport) of each restricted-access audit row emitted."""
    from server.identity.app import namespace_classification as nc
    from server.settings import settings

    noted: list[tuple[str, str, str]] = []

    async def _emit(event_type, **kw):
        assert event_type == "namespace.restricted_access"
        noted.append((kw["namespace"], kw["subject"]["op"], kw["subject"]["transport"]))
        return "hash"

    monkeypatch.setattr("server.observability.audit.emit", _emit)
    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    monkeypatch.setattr(nc, "is_restricted_cached", lambda org, ns: ns == "secret-ns")
    return noted


async def _served(auth: AuthInfo, namespace: str):
    """`audit.list` naming `namespace` as a transport runs its handler for `auth`: the
    handler, then the restricted-access row of the namespace its check admitted the
    caller on (`gates.handled`)."""
    from server.core import request_work
    from server.insights.api.models_audit import AuditListInput
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    request_work.begin()
    body = AuditListInput(org="dev", namespace=namespace)
    return await gates.handled(OPERATIONS_BY_NAME["audit.list"], auth, None, body, transport="http")


def _restrict(monkeypatch, *namespaces: str) -> None:
    """Classify `namespaces` restricted in the directory, CH-free."""
    from server.identity.app import namespace_classification as nc

    async def _set(org):
        return frozenset(namespaces)

    monkeypatch.setattr(nc, "restricted_set", _set)


@pytest.mark.parametrize(
    "roles",
    [(Role.ADMIN, Role.WRITER), (Role.ORG_ADMIN,)],
    ids=["wildcard-token", "org-admin"],
)
@pytest.mark.asyncio
async def test_restricted_namespace_is_hidden_when_named(monkeypatch, roles) -> None:
    """A restricted namespace is read only by a token that names it AND a
    direct grant. The org-wide branch hides it (resolve_org_scope); naming it
    explicitly must not be the way round that — a `*` token or an org admin
    gets the same empty page an inaccessible namespace gets."""
    import server.auth.context as ctx
    from server.insights.app import audit as h

    _restrict(monkeypatch, "secret-ns")
    svc = _auth("svc", ("*",), roles)
    monkeypatch.setattr(ctx, "current_auth", lambda: svc)

    async def _mine(org, subject=None):
        return []

    monkeypatch.setattr(ctx, "resolve_my_namespaces", _mine)

    class _Raise(_CH):
        async def query_all(self, *a, **k):
            raise AssertionError("a hidden restricted namespace must not hit ClickHouse")

    monkeypatch.setattr(h, "get_client", lambda: _Raise())
    noted = _note_access(monkeypatch)
    out = await _served(svc, "secret-ns")
    assert out.rows == [] and out.next_cursor is None
    assert noted == []


@pytest.mark.asyncio
async def test_restricted_namespace_reads_for_a_named_token_with_a_grant(monkeypatch) -> None:
    """The two-factor reader (token names it + direct grant) still reads it."""
    import server.auth.authz as authz
    import server.auth.context as ctx
    from server.insights.app import audit as h

    _restrict(monkeypatch, "secret-ns")
    ann = _auth("ann", ("secret-ns",), (Role.VIEWER,))
    monkeypatch.setattr(ctx, "current_auth", lambda: ann)

    async def _grant(org, namespace, subject):
        return Role.VIEWER

    monkeypatch.setattr(authz, "grant_role_for", _grant)
    noted = _note_access(monkeypatch)
    ch = _CH()
    monkeypatch.setattr(h, "get_client", lambda: ch)
    await _served(ann, "secret-ns")
    assert ch.queried is True
    assert noted == [("secret-ns", "audit.list", "http")]  # the access row a read of it writes


@pytest.mark.asyncio
async def test_an_org_admin_with_a_listed_claim_reads_the_same_span_both_ways(
    monkeypatch, member_of_own_ns
) -> None:
    """An org admin whose claim lists namespaces reads its org whole, as the gate admits it
    to every standard namespace there (`authz.org_reach`), and so does a `*` claim. On a
    token its principal does not use itself, a third-party client's sign-in session, it
    reads, org-wide, the namespaces its claim and grants reach, the span naming one admits
    it to."""
    import dataclasses

    import server.auth.context as ctx
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as h

    ch = member_of_own_ns
    for claim in (("own-ns",), ("*",)):
        admin = _auth("ops", claim, (Role.ORG_ADMIN,))
        monkeypatch.setattr(ctx, "current_auth", lambda admin=admin: admin)
        # Org-wide: the whole org, no member list.
        await h.handle_audit_list(AuditListInput(org="dev"))
        assert "ns_list" not in ch.params and "{ns_list:Array(String)}" not in ch.sql
        assert "erasure_org" in ch.params  # the org's `-` holds erasure rows it decides
        # Named: another namespace is read too.
        ch.sql = ""
        await h.handle_audit_list(AuditListInput(org="dev", namespace="other-ns"))
        assert ch.params.get("ns") == "other-ns"
    session = dataclasses.replace(_auth("ops", ("own-ns",), (Role.ORG_ADMIN,)), session_id="s1")
    monkeypatch.setattr(ctx, "current_auth", lambda: session)
    # Org-wide: the member span.
    await h.handle_audit_list(AuditListInput(org="dev"))
    assert "namespace IN {ns_list:Array(String)}" in ch.sql and ch.params["ns_list"] == ["own-ns"]
    assert "erasure_org" not in ch.params  # a member's span admits no `-`
    # Named: the same span, its own namespace read and another refused.
    ch.sql = ""
    await h.handle_audit_list(AuditListInput(org="dev", namespace="own-ns"))
    assert ch.params.get("ns") == "own-ns"
    ch.sql = ""
    out = await h.handle_audit_list(AuditListInput(org="dev", namespace="other-ns"))
    assert out.rows == [] and ch.sql == ""


@pytest.mark.asyncio
async def test_an_org_admin_token_with_a_role_map_reads_only_its_map(
    monkeypatch, member_of_own_ns
) -> None:
    """A token scoped to namespaces reads as a member does, whatever its flat roles and
    claim: with no namespace named it reads the namespaces its map lets it read, and a
    namespace the map does not name is the empty page. Fails when the org-wide branch
    takes the token on its flat `org_admin` and `*` claim."""
    import server.auth.context as ctx
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as h

    ch = member_of_own_ns
    mapped = AuthInfo(
        subject="ops",
        org="dev",
        namespaces=("*", "own-ns"),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
        ns_roles=(("own-ns", "viewer"),),
    )
    monkeypatch.setattr(ctx, "current_auth", lambda: mapped)
    await h.handle_audit_list(AuditListInput(org="dev"))
    assert "namespace IN {ns_list:Array(String)}" in ch.sql and ch.params["ns_list"] == ["own-ns"]
    ch.sql = ""
    await h.handle_audit_list(AuditListInput(org="dev", namespace="own-ns"))
    assert ch.params.get("ns") == "own-ns"
    ch.sql = ""
    out = await h.handle_audit_list(AuditListInput(org="dev", namespace="other-ns"))
    assert out.rows == [] and out.next_cursor is None and ch.sql == ""


def _mapped(ns_roles: dict[str, str]) -> AuthInfo:
    """A service account's token scoped to namespaces: no flat role, and a claim that
    names the map's namespaces."""
    return AuthInfo(
        subject="sa:bot",
        org="dev",
        namespaces=tuple(ns_roles),
        roles=(),
        is_service_account=True,
        ns_roles=tuple(ns_roles.items()),
    )


async def _named(ch: _Capture, namespace: str, served_for: AuthInfo | None = None) -> str | None:
    """The namespace `audit.list` bound for a call naming `namespace`; None when it
    answered the empty page and ran no statement. With `served_for`, the call runs as a
    transport runs it for that token (`_served`)."""
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as h

    ch.sql, ch.params = "", {}
    if served_for is not None:
        out = await _served(served_for, namespace)
    else:
        out = await h.handle_audit_list(AuditListInput(org="dev", namespace=namespace))
    assert out.rows == [] and out.next_cursor is None
    assert (ch.sql == "") == ("ns" not in ch.params)
    return ch.params.get("ns")


@pytest.mark.asyncio
async def test_a_scoped_token_reads_a_repository_outside_its_map_as_a_repository_is_read(
    monkeypatch, member_of_own_ns
) -> None:
    """A repository the map does not name is read where the org reads it or the token's
    subject holds a grant on it, the rule of any read of a repository. One the org does
    not read and the subject holds no grant on is the empty page, and so is a restricted
    one whatever grant the subject holds."""
    import server.auth.authz as authz
    import server.auth.context as ctx

    ch = member_of_own_ns
    org_reads: set[str] = set()
    granted: set[str] = set()

    async def _org_readable(org, namespace):
        return namespace in org_reads

    async def _grant(org, namespace, subject):
        return Role.VIEWER if subject == "sa:bot" and namespace in granted else None

    repositories = {"repo", "secret-repo"}
    monkeypatch.setattr(authz, "_is_code_namespace", lambda org, ns: ns in repositories)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", _org_readable)
    monkeypatch.setattr(authz, "grant_role_for", _grant)
    _restrict(monkeypatch, "secret-repo")
    monkeypatch.setattr(ctx, "current_auth", lambda: _mapped({"own-ns": "viewer"}))

    assert await _named(ch, "repo") is None
    # The two reads of a repository, each alone.
    org_reads.add("repo")
    assert await _named(ch, "repo") == "repo"
    org_reads.clear()
    granted.add("repo")
    assert await _named(ch, "repo") == "repo"
    # The grant that reads `repo` reads no restricted repository the map does not name.
    granted.add("secret-repo")
    assert await _named(ch, "secret-repo") is None
    # A namespace that is no repository is read by the map alone, whatever the grant.
    granted.add("other-ns")
    assert await _named(ch, "other-ns") is None


@pytest.mark.parametrize("granted", [True, False], ids=["direct-grant", "no-grant"])
@pytest.mark.asyncio
async def test_a_scoped_token_reads_a_restricted_namespace_its_map_names_only_with_a_direct_grant(
    monkeypatch, granted
) -> None:
    """The map's role on a restricted namespace is one factor and the subject's direct
    grant the other. Without the grant the namespace is left out of the read that names
    none and is the empty page when named, and no restricted-access row is written."""
    import server.auth.authz as authz
    import server.auth.context as ctx
    import server.core.grant_cache as grant_cache
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as h

    _restrict(monkeypatch, "secret-ns")
    ranks = {"secret-ns": 1} if granted else {}

    async def _read(org, subject):
        return grant_cache.GrantMap(ranks=ranks if subject == "sa:bot" else {})

    async def _grant(org, namespace, subject):
        return Role.VIEWER if (namespace, subject) == ("secret-ns", "sa:bot") and granted else None

    monkeypatch.setattr(grant_cache, "_read", _read)
    monkeypatch.setattr(authz, "grant_role_for", _grant)
    mapped = _mapped({"secret-ns": "viewer", "own-ns": "viewer"})
    monkeypatch.setattr(ctx, "current_auth", lambda: mapped)
    noted = _note_access(monkeypatch)
    ch = _Capture()
    monkeypatch.setattr(h, "get_client", lambda: ch)

    await h.handle_audit_list(AuditListInput(org="dev"))
    assert ch.params["ns_list"] == (["own-ns", "secret-ns"] if granted else ["own-ns"])
    assert noted == []
    bound = await _named(ch, "secret-ns", served_for=mapped)
    assert bound == ("secret-ns" if granted else None)
    assert noted == ([("secret-ns", "audit.list", "http")] if granted else [])
    # The other namespace of the map is read either way.
    assert await _named(ch, "own-ns") == "own-ns"


def _erasure_rows() -> list[tuple[str, str, str, str, str]]:
    """(event_type, namespace, subject, request_id, what hides it) of the rows under `-`,
    each subject as its writer builds it, and a `memory.set` row in `mine`. What hides a
    row: `vault` hidden ("vault"), `col-secret` unreadable ("col"), any hidden name
    ("any"), or nothing ("").

    - Namespace-list sagas naming `[mine, vault]`, `[mine]` and `[mine, col-secret]`,
      with every row a saga writes (`saga.py`, `replay.py`, `workers/recovery.py`).
    - Speaker sagas naming `[mine, vault]`, `[mine, col-secret]` and `[mine]`, and a
      user's saga.
    - The transport rows of a speaker request (`speaker_saga.request_audit_subject`) and
      of a speaker preview (`speaker_preview.preview_audit_subject`) naming each set.
    - The transport rows of a namespace-list and a user request, and of a user export and
      an export of `-` (`audit.input_subject`).
    - The handler's records of a user export, an export of `-`, and namespace-list exports
      sent as a name, an array and an object (`handlers.handle_erasure_export`).
    - A row of another op under `-`."""
    import json

    from server.erasure.api.erasure import ErasureExportInput, ErasureRequestInput
    from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput
    from server.erasure.app.speaker_preview import preview_audit_namespace, preview_audit_subject
    from server.erasure.app.speaker_saga import request_audit_subject
    from server.erasure.domain.scopes import shown_scope
    from server.observability.audit import input_subject
    from tests.unit import speaker_world as sw

    ops = "ops@example.com"
    rows = []

    def saga(eid: str, scope_type: str, value: str, by: str, *, every: bool = False) -> None:
        started = {"erasure_id": eid, "scope_type": scope_type, "requester": ops}
        started["scope_value"] = shown_scope(scope_type, value)
        failed = {"erasure_id": eid, "requester": ops, "steps_completed": []}
        failed["error"] = "a code.refresh pass is indexing 'vault'"
        recovered = {"erasure_id": eid, "attempts": 2, "previously_completed": []}
        abandoned = {"erasure_id": eid, "attempts": 5, "completed_steps": [], "residue_count": 0}
        abandoned |= {"reason": "max_attempts exceeded", "last_error": failed["error"]}
        written = [
            ("erasure.started", started),
            ("erasure.completed", {**started, "replayed": True}),
        ]
        if every:
            written += [
                ("erasure.failed", failed),
                ("erasure.recovered", recovered),
                ("erasure.abandoned", abandoned),
            ]
        rows.extend((event, "-", json.dumps(subject), eid, by) for event, subject in written)

    def listed(*names: str) -> str:
        return json.dumps({"namespaces": list(names), "external": False})

    def speaker(*names: str) -> str:
        return json.dumps(sw.request(namespaces=list(names)))

    saga("e-hidden", "namespace_list", listed("mine", "vault"), "vault", every=True)
    saga("e-shown", "namespace_list", listed("mine"), "", every=True)
    saga("e-col", "namespace_list", listed("mine", "col-secret"), "")
    saga("s-hidden", "speaker", speaker("mine", "vault"), "vault")
    saga("s-col", "speaker", speaker("mine", "col-secret"), "col")
    saga("s-shown", "speaker", speaker("mine"), "")
    saga("u-1", "user_id", "ana@example.com", "")
    for i, (names, by) in enumerate(
        ((["mine", "vault"], "vault"), (["mine", "other"], ""), (["mine", "col-secret"], "col"))
    ):
        request = ErasureRequestInput.model_construct(
            org="dev",
            scope_type="speaker",
            scope_value=speaker(*names),
            requester=ops,
            reference="",
            preview_sha256="",
        )
        subject = request_audit_subject(request, None)
        rows.append(("erasure.request", "-", json.dumps(subject), f"r-{i}", by))
        preview = ErasureSpeakerPreviewInput(
            org="dev", namespaces=names, identifiers={"emails": ["ana@example.com"]}
        )
        answer = {"namespaces": [], "preview_sha256": ""}
        assert preview_audit_namespace(preview, answer) == "-"
        subject = preview_audit_subject(preview, answer)
        rows.append(("erasure.speaker_preview", "-", json.dumps(subject), f"p-{i}", by))
    for rid, scope_type, value, by in (
        ("q-list", "namespace_list", json.dumps(["mine", "vault"]), "any"),
        ("q-user", "user_id", "ana@example.com", ""),
    ):
        request = ErasureRequestInput(
            org="dev", scope_type=scope_type, scope_value=value, requester=ops
        )
        rows.append(
            ("erasure.request", "-", json.dumps(request_audit_subject(request, None)), rid, by)
        )
    for rid, scope_type, value, by in (
        ("q-xuser", "user_id", "ana@example.com", ""),
        ("q-xdash", "namespace", "-", "any"),
    ):
        export = ErasureExportInput(
            org="dev", scope_type=scope_type, scope_value=value, requester=ops
        )
        rows.append(("erasure.export", "-", json.dumps(input_subject(export)), rid, by))
    for rid, scope_type, value, by in (
        ("x-user", "user_id", "ana@example.com", ""),
        ("x-dash", "namespace", "-", ""),
        ("x-name", "namespace_list", "vault", "vault"),
        ("x-array", "namespace_list", json.dumps(["mine", "vault"]), "vault"),
        ("x-object", "namespace_list", json.dumps({"namespaces": ["mine"]}), ""),
        ("x-col", "namespace_list", json.dumps(["mine", "col-secret"]), ""),
    ):
        record = {"scope_type": scope_type, "scope_value": value, "requester": ops, "counts": {}}
        rows.append(("erasure.exported", "-", json.dumps(record), rid, by))
    rows.append(("org.update", "-", json.dumps({"org": "dev", "name": "Dev"}), "o-1", ""))
    rows.append(("memory.set", "mine", json.dumps({"key": "ana@example.com"}), "m-1", ""))
    return rows


def _kept(hidden: list[str], *, col_read: bool, namespace: str | None) -> list[tuple[str, str]]:
    """(event_type, request_id) of the `_erasure_rows` in `namespace` (None: every one) a
    reader keeps that cannot read `hidden`, nor `col-secret` unless `col_read`."""
    kept = []
    for event, ns, _, rid, by in _erasure_rows():
        if namespace is not None and ns != namespace:
            continue
        if "*" in hidden and ns == "-" and event.startswith("erasure."):
            continue
        if (by == "vault" and "vault" in hidden) or (by == "col" and not col_read):
            continue
        if by == "any" and hidden:
            continue
        kept.append((event, rid))
    return sorted(kept)


class _AuditLog:
    """A client over a clickhouse-local `loom.audit_log` holding `_erasure_rows`."""

    async def query_all(self, sql, params=None, **_):
        from tests.unit.clickhouse_local import ddl, run

        insert = (
            "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject, request_id)"
            " SELECT r.1, 'dev', r.2, 'ops', r.3, r.4"
            " FROM (SELECT arrayJoin({audit_rows:Array(Tuple(String, String, String, String))}) AS r)"
        )
        audit_rows = [row[:4] for row in _erasure_rows()]
        return run([ddl("audit_log"), insert], sql, {**(params or {}), "audit_rows": audit_rows})


async def _listed(
    monkeypatch, hidden: list[str], namespace: str | None, readable: tuple[str, ...] = ()
) -> list[tuple[str, str]]:
    """(event_type, request_id) of the rows an org admin's audit.list keeps, `hidden` its
    hidden namespaces and `readable` the collections it reads, read through the handler's
    own scope on clickhouse-local."""
    from unittest.mock import AsyncMock

    import server.auth.authz as authz
    import server.auth.context as ctx
    from server.auth import sharing
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as h

    seen: dict = {}

    async def page(org, **kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(ctx, "current_auth", lambda: _auth("ops", ("*",), (Role.ORG_ADMIN,)))
    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", AsyncMock(return_value=hidden))
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=list(readable)))
    monkeypatch.setattr(authz, "row_in_scope", AsyncMock(return_value=True))
    monkeypatch.setattr(h, "gate_row", AsyncMock())
    monkeypatch.setattr(h.audit_repo, "list_page", page)
    await h.handle_audit_list(AuditListInput(org="dev", namespace=namespace))
    rows = await _AuditLog().query_all(
        f"SELECT event_type, request_id FROM loom.audit_log WHERE org = {{org:String}} {seen['scope_where']}",
        {**seen["scope_params"], "org": "dev"},
    )
    return sorted((r["event_type"], r["request_id"]) for r in rows)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("namespace", [None, "-"], ids=["org-wide", "named-dash"])
@pytest.mark.asyncio
async def test_an_erasure_naming_a_namespace_hidden_from_the_org_admin_is_not_listed(
    monkeypatch, namespace
) -> None:
    """An org admin that cannot read `vault` keeps none of a saga's rows whose started row
    names it (its failure, recovery and abandonment name no scope but carry its id and
    may name the namespace in their error), nor a speaker request's, preview's or
    namespace-list export's naming it, nor a namespace-list or `-` call row, whose names it
    cannot decide on. It keeps the other sagas, a user's request,
    export and records, and the record of an export of `-`. A speaker row naming a
    collection it cannot read is left out though nothing is hidden; a namespace-list one
    is not. The same with `-` named."""
    for hidden, readable in (
        (["vault"], ()),
        ([], ()),
        ([], ("col-secret",)),
    ):
        listed = await _listed(monkeypatch, hidden, namespace, readable)
        assert listed == _kept(hidden, col_read=bool(readable), namespace=namespace), hidden
    every = sorted((e, rid) for e, ns, _, rid, _ in _erasure_rows() if namespace in (None, ns))
    assert await _listed(monkeypatch, [], namespace, ("col-secret",)) == every


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_audit_list_of_dash_shows_no_erasure_row_while_the_hidden_set_is_unread(
    monkeypatch,
) -> None:
    """An org admin naming `-` while what an org-wide read hides from it cannot be told
    keeps the org's own rows there and no erasure row."""
    assert await _listed(monkeypatch, ["*"], "-") == [("org.update", "o-1")]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_user_export_shows_an_erasure_row_as_audit_list_does() -> None:
    """A user export's audit section reads the rows whose subject holds the user: the
    erasure rows under `-` are left out as audit.list leaves them out, and a hidden set
    that could not be read leaves out every one."""
    from server.erasure.store import exports

    def kept(rows):
        return sorted((r["event_type"], r["request_id"]) for r in rows)

    shown = exports.Shown(hidden=("vault",), collections=())
    rows = await exports.export_audit_by_subject_substring(
        "dev", "ops@example.com", limit=1000, shown=shown, ch=_AuditLog()
    )
    holding = {
        (e, rid) for e, _, subject, rid, _ in _erasure_rows() if "ops@example.com" in subject
    }
    assert kept(rows) == sorted(holding & set(_kept(["vault"], col_read=False, namespace=None)))
    assert {("erasure.started", "e-hidden"), ("erasure.exported", "x-user")} <= holding
    unread = exports.Shown(hidden=("*",))
    rows = await exports.export_audit_namespaces(
        "dev", ["-"], limit=1000, shown=unread, ch=_AuditLog()
    )
    assert kept(rows) == [("org.update", "o-1")]
