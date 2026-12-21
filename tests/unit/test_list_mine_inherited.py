"""A client token's membership list shows what it reads
through its creator, minus restricted namespaces; the doctor counts a
restricted repository the token names as readable."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

import server.cli.doctor_client as dc
import server.identity.app.namespace as ns_mod
import server.identity.app.namespace_membership as membership
from server.auth.jwt import AuthInfo
from server.operations.base import Role

ORG = "clickhouse"
SA = "sa:claude-code-2be2ef"


def _grant(ns: str, subject: str, role: str = "viewer", kind: str = "memory") -> dict[str, Any]:
    return {
        "namespace": ns,
        "role": role,
        "status": "active",
        "pending_role": None,
        "pending_since": None,
        "joined_at": datetime(2026, 9, 18),
        "visibility": "private",
        "kind": kind,
        "description": "",
        "is_new": 0,
        "_subject": subject,
    }


class _FakeCH:
    def __init__(self, grants: list[dict[str, Any]], sa: dict[str, Any] | None):
        self.grants, self.sa, self.calls = grants, sa, []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.calls.append(sql.split()[0] if sql.strip() else "")
        subs = set((params or {}).get("subs") or [])
        return [dict(g) for g in self.grants if g["_subject"] in subs]

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        assert "service_accounts" in sql
        if self.sa is None:
            return None
        return {
            "bounded_creator": self.sa["created_by"],
            "bounded_lineage": [],
            "lineage_count": 0,
            "subject_bytes": len(self.sa["created_by"].encode()),
            "revoked_at": None,
            "expires_at": None,
            "inherit_creator_grants": self.sa["inherit_creator_grants"],
            "kind": "",
        }


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch):
    import server.auth.aliases as aliases
    import server.identity.app.namespace_classification as nc

    state: dict[str, Any] = {"restricted": frozenset({"code-private"})}

    async def _aliases(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject, subject + "@x"] if subject == "jdoe" else [subject]

    async def _restricted(org: str) -> frozenset[str]:
        return state["restricted"]

    monkeypatch.setattr(aliases, "subject_aliases", _aliases)
    monkeypatch.setattr(nc, "restricted_set", _restricted)
    monkeypatch.setattr(ns_mod, "resolve_subject", lambda s: s or SA)
    return state


def _install(monkeypatch: pytest.MonkeyPatch, fake: _FakeCH, auth: AuthInfo | None) -> None:
    import server.auth.context as ctx

    monkeypatch.setattr(membership, "get_client", lambda: fake)
    monkeypatch.setattr(ctx, "current_auth", lambda: auth)


@pytest.mark.asyncio
async def test_a_client_token_lists_its_creators_namespaces_as_inherited(
    wired, monkeypatch
) -> None:
    from server.identity.api.models import NamespaceListMineInput

    fake = _FakeCH(
        [
            _grant("code-private", SA, "viewer", "code"),  # its own grant
            _grant("jdoe", "jdoe", "admin"),  # creator, login spelling
            _grant("personal-lz", "jdoe@x", "admin"),  # creator, email spelling
            _grant("code-clickhouse", "jdoe", "admin", "code"),
            _grant("code-private", "jdoe", "admin", "code"),  # restricted: never inherited
            _grant("core-tracker", "jdoe", "admin", "qa"),
        ],
        {"created_by": "jdoe", "inherit_creator_grants": True},
    )
    auth = AuthInfo(
        subject=SA,
        org=ORG,
        namespaces=("jdoe", "code-private"),
        roles=(Role.WRITER,),
        is_service_account=True,
    )
    _install(monkeypatch, fake, auth)
    out = await membership.handle_namespace_list_mine(NamespaceListMineInput(org=ORG, subject=SA))
    rows = {r.namespace: r for r in out.rows}
    assert rows["code-private"].role == "viewer" and rows["code-private"].inherited is False
    assert rows["jdoe"].role == "jwt" and rows["jdoe"].inherited is False
    assert rows["personal-lz"].inherited is True and rows["personal-lz"].role == "admin"
    assert rows["code-clickhouse"].inherited is True and rows["code-clickhouse"].kind == "code"
    assert rows["core-tracker"].inherited is True
    assert set(rows) == {
        "code-private",
        "jdoe",
        "personal-lz",
        "code-clickhouse",
        "core-tracker",
    }
    # A flat token's own role there is not asked: over MCP its grant rows name none.
    lean = _mcp_token_roles(out)
    assert lean["code-private"] is None and lean["personal-lz"] is None


@pytest.mark.asyncio
async def test_no_inheritance_when_opted_out_revoked_or_not_a_service_account(
    wired, monkeypatch
) -> None:
    from server.identity.api.models import NamespaceListMineInput

    grants = [_grant("jdoe", "jdoe", "admin"), _grant("own", SA, "writer")]
    for sa in ({"created_by": "jdoe", "inherit_creator_grants": False}, None):
        fake = _FakeCH(grants, sa)
        _install(
            monkeypatch,
            fake,
            AuthInfo(
                subject=SA,
                org=ORG,
                namespaces=("own",),
                roles=(Role.WRITER,),
                is_service_account=True,
            ),
        )
        out = await membership.handle_namespace_list_mine(
            NamespaceListMineInput(org=ORG, subject=SA)
        )
        assert [r.namespace for r in out.rows] == ["own"]
    # a person never inherits anything
    monkeypatch.setattr(ns_mod, "resolve_subject", lambda s: "jdoe")
    fake = _FakeCH(grants, {"created_by": "someone", "inherit_creator_grants": True})
    _install(
        monkeypatch,
        fake,
        AuthInfo(
            subject="jdoe",
            org=ORG,
            namespaces=("jdoe",),
            roles=(Role.ADMIN,),
            is_service_account=False,
        ),
    )
    out = await membership.handle_namespace_list_mine(
        NamespaceListMineInput(org=ORG, subject="jdoe")
    )
    assert [r.namespace for r in out.rows] == ["jdoe"] and not any(r.inherited for r in out.rows)


def test_doctor_counts_a_named_restricted_repository_as_added_not_excluded() -> None:
    rows = [
        {"namespace": "jdoe", "role": "jwt", "kind": "memory"},
        {"namespace": "code-private", "role": "viewer", "kind": "code"},
        {"namespace": "code-private-26-8", "role": "viewer", "kind": "code"},
        {"namespace": "code-lumen", "role": "admin", "kind": "code", "inherited": True},
    ]
    repos = {
        "repos": [
            {
                "namespace": "code-private",
                "repo": "org/private",
                "branch": "master",
                "classification": "restricted",
            },
            {
                "namespace": "code-private-26-8",
                "repo": "org/private",
                "branch": "26.8",
                "classification": "restricted",
            },
            {
                "namespace": "code-lumen",
                "repo": "org/lumen",
                "branch": "master",
                "classification": "restricted",
            },
        ]
    }

    def post_json(*_a: Any, **_k: Any):
        return 200, repos

    claims = {"org": ORG, "namespaces": ["jdoe", "code-private", "code-private-26-8"]}
    _, grade, detail = dc.reads_check("https://loom.test", "tok", claims, rows, post_json, True)
    assert grade == "PASS"
    assert "restricted, added to this token: org/private (2 branches)" in detail
    assert "not included: org/lumen" in detail
    assert "org/private" not in detail.split("not included:")[1]


@pytest.mark.asyncio
async def test_an_unreadable_restricted_set_lists_nothing_inherited(wired, monkeypatch) -> None:
    """Inheritance never reads a restricted namespace. When the
    restricted set cannot be read, which namespaces are restricted is unknown,
    so nothing is listed as inherited — the token's own rows still are."""
    import server.identity.app.namespace_classification as nc
    from server.identity.api.models import NamespaceListMineInput

    async def _unreadable(org: str) -> frozenset[str]:
        raise RuntimeError("replica away")

    monkeypatch.setattr(nc, "restricted_set", _unreadable)
    fake = _FakeCH(
        [
            _grant("code-private", SA, "viewer", "code"),  # its own grant
            _grant("code-clickhouse", "jdoe", "admin", "code"),
            _grant("code-private", "jdoe", "admin", "code"),  # restricted in truth
        ],
        {"created_by": "jdoe", "inherit_creator_grants": True},
    )
    auth = AuthInfo(
        subject=SA,
        org=ORG,
        namespaces=("code-private",),
        roles=(Role.WRITER,),
        is_service_account=True,
    )
    _install(monkeypatch, fake, auth)
    out = await membership.handle_namespace_list_mine(NamespaceListMineInput(org=ORG, subject=SA))
    rows = {r.namespace: r for r in out.rows}
    assert set(rows) == {"code-private"}
    assert rows["code-private"].inherited is False


@pytest.mark.asyncio
async def test_a_claim_lists_no_namespace_of_another_org(wired, monkeypatch) -> None:
    """A claim names namespaces of the token's own org: in another org a platform admin
    lists only its grants there, never a namespace sharing a claimed name."""
    from server.identity.api.models import NamespaceListMineInput

    fake = _FakeCH([], None)
    admin = AuthInfo(
        subject="jdoe",
        org=ORG,
        namespaces=("jdoe",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    _install(monkeypatch, fake, admin)
    mine = await membership.handle_namespace_list_mine(
        NamespaceListMineInput(org=ORG, subject="jdoe")
    )
    assert [(r.namespace, r.role) for r in mine.rows] == [("jdoe", "jwt")]
    other = await membership.handle_namespace_list_mine(
        NamespaceListMineInput(org="other", subject="jdoe")
    )
    assert other.rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER, Role.ADMIN])
async def test_a_claim_only_row_names_the_role_the_token_holds_there(
    wired, monkeypatch, role: Role
) -> None:
    """A namespace the token names with no grant row behind it is listed as `jwt`, the
    marker a client tells it by, with the role the gate admits the token at there."""
    from server.identity.api.models import NamespaceListMineInput

    fake = _FakeCH([], None)
    auth = AuthInfo(
        subject="jdoe", org=ORG, namespaces=("team",), roles=(role,), is_service_account=False
    )
    _install(monkeypatch, fake, auth)
    mine = await membership.handle_namespace_list_mine(
        NamespaceListMineInput(org=ORG, subject="jdoe")
    )
    assert [(r.namespace, r.role, r.token_role) for r in mine.rows] == [
        ("team", "jwt", role.name.lower())
    ]


@pytest.mark.asyncio
async def test_a_claim_only_row_the_gate_admits_at_no_role_names_none(wired, monkeypatch) -> None:
    """A restricted namespace, or a collection no grant reaches, refuses every read: its
    row names no role rather than `viewer`."""
    from server.auth.authz import CachedGate
    from server.identity.api.models import NamespaceListMineInput

    async def _refuses(self: Any, namespace: str, role: Role) -> bool:
        return False

    monkeypatch.setattr(CachedGate, "admits", _refuses)
    auth = AuthInfo(
        subject="jdoe", org=ORG, namespaces=("team",), roles=(Role.ADMIN,), is_service_account=False
    )
    _install(monkeypatch, _FakeCH([], None), auth)
    mine = await membership.handle_namespace_list_mine(
        NamespaceListMineInput(org=ORG, subject="jdoe")
    )
    assert [(r.namespace, r.role, r.token_role) for r in mine.rows] == [("team", "jwt", None)]
    # The MCP form leaves null fields out; this one says the token holds no role there.
    assert _mcp_token_roles(mine) == {"team": "none"}


def _mcp_token_roles(mine: Any) -> dict[str, Any]:
    """Each row's `token_role` as an MCP client reads the answer."""
    from server.transport.lean_results import mcp_op_result

    out = mcp_op_result("namespace.list_mine", mine.model_dump(mode="json"), {}, None)
    return {r["namespace"]: r.get("token_role") for r in out["rows"]}


@pytest.mark.asyncio
async def test_a_gate_that_cannot_answer_lists_the_claim_only_row_without_its_role(
    wired, monkeypatch
) -> None:
    """The role a token holds is a label: a gate that fails leaves `token_role` None,
    noted, and the list still answers."""
    from server.auth.authz import CachedGate
    from server.identity.api.models import NamespaceListMineInput
    from server.observability import degradations

    async def _refuses(self: Any, namespace: str, role: Role) -> bool:
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(CachedGate, "admits", _refuses)
    auth = AuthInfo(
        subject="jdoe",
        org=ORG,
        namespaces=("team",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    _install(monkeypatch, _FakeCH([], None), auth)
    with degradations.scoped() as noted:
        mine = await membership.handle_namespace_list_mine(
            NamespaceListMineInput(org=ORG, subject="jdoe")
        )
        degraded = degradations.current()
        # An unread role is not said to be none: `degraded` says why it is missing.
        assert mine.token_roles_read is False
        assert _mcp_token_roles(mine) == {"team": None}
    assert [(r.namespace, r.role, r.token_role) for r in mine.rows] == [("team", "jwt", None)]
    assert noted and degraded[0].startswith("namespace.list_mine: token_roles_unread")


@pytest.mark.asyncio
@pytest.mark.claim_cap
async def test_a_scoped_tokens_rows_name_the_role_its_map_gives_there(wired, monkeypatch) -> None:
    """A token scoped per namespace acts by its `ns_roles`, capped at the subject's live
    grant: its claim-only row names its map's role, a grant row names the token's own role
    beside the grant's, which can be higher than the token holds, and a grant row outside
    its map names none: the gate refuses the token there."""
    from server.core import grant_cache
    from server.identity.api.models import NamespaceListMineInput

    async def _grants(org: str, subject: str) -> grant_cache.GrantMap:
        ranks = {"team": 3, "ops": 3} if subject == "ben" else {}
        return grant_cache.GrantMap(ranks=ranks)

    monkeypatch.setattr(grant_cache, "_read", _grants)
    monkeypatch.setattr(ns_mod, "resolve_subject", lambda s: "ben")
    auth = AuthInfo(
        subject="ben",
        org=ORG,
        namespaces=("gated", "team"),
        roles=(),
        ns_roles=(("gated", "admin"), ("team", "viewer")),
        is_service_account=False,
    )
    grants = [_grant("team", "ben", "admin"), _grant("ops", "ben", "admin")]
    _install(monkeypatch, _FakeCH(grants, None), auth)
    mine = await membership.handle_namespace_list_mine(
        NamespaceListMineInput(org=ORG, subject="ben")
    )
    assert sorted((r.namespace, r.role, r.token_role) for r in mine.rows) == [
        ("gated", "jwt", "admin"),
        ("ops", "admin", None),
        ("team", "admin", "viewer"),
    ]
    # The answer says it read them, so a client tells the null on `ops` from not asked; over
    # MCP, the grant row where the token holds nothing says so, unlike a flat token's.
    assert mine.token_roles_read is True
    assert _mcp_token_roles(mine) == {"gated": "admin", "ops": "none", "team": "viewer"}


@pytest.mark.asyncio
@pytest.mark.claim_cap
async def test_a_delegated_tokens_rows_name_the_role_its_creators_grant_allows(
    wired, monkeypatch
) -> None:
    """A delegated token acts within its claim and its creator's live grant, whatever its
    subject holds: a grant row of its subject names the token's own role, at most the
    creator's, and a grant row outside its claim names none."""
    import server.auth.authz as authz
    from server.core import grant_cache
    from server.identity.api.models import NamespaceListMineInput

    async def _grants(org: str, subject: str) -> grant_cache.GrantMap:
        # The subject administers both; its creator only views team.
        ranks = {"team": 3, "ops": 3} if subject == "bot" else {"team": 1}
        return grant_cache.GrantMap(ranks=ranks)

    async def _creator_active(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(grant_cache, "_read", _grants)
    monkeypatch.setattr(authz, "_check_creator", _creator_active)
    monkeypatch.setattr(ns_mod, "resolve_subject", lambda s: "bot")
    auth = AuthInfo(
        subject="bot",
        org=ORG,
        namespaces=("team",),
        roles=(Role.WRITER,),
        is_service_account=True,
        creator="alice",
        parents=("parent-jti",),
        parent_subjects=("alice",),
        parent_iats=(1,),
    )
    grants = [_grant("team", "bot", "admin"), _grant("ops", "bot", "admin")]
    _install(monkeypatch, _FakeCH(grants, None), auth)
    mine = await membership.handle_namespace_list_mine(
        NamespaceListMineInput(org=ORG, subject="bot")
    )
    assert sorted((r.namespace, r.role, r.token_role) for r in mine.rows) == [
        ("ops", "admin", None),
        ("team", "admin", "viewer"),
    ]
    assert _mcp_token_roles(mine) == {"ops": "none", "team": "viewer"}
