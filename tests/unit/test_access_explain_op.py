"""`knowledge.access.explain` over fake stores: which copies a caller may explain is decided
before any document row is read, each code comes from evidence that was read, and a read
that fails refuses 503 rather than answer a code it did not establish."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, fail_closed, service_accounts, sharing
from server.auth import directory as namespace_directory
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.auth.reader_identity import ReaderIdentity
from server.code.app.index import repo_registry
from server.code.domain.index import repos
from server.core import grant_cache
from server.core.errors import BackendUnavailableError
from server.core.principals import personal_name
from server.identity.app import namespace_classification
from server.knowledge.api.models_access_explain import (
    KnowledgeAccessExplainInput,
    KnowledgeAccessExplainOutput,
)
from server.knowledge.api.ops_access_explain import knowledge_access_explain
from server.knowledge.app import access_explain as ae
from server.knowledge.app import copy_freshness
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.serving import Serving
from server.knowledge.domain.sources import mirror_uri
from server.operations.base import Role, grant_rank
from tests.unit.code_fixtures import repo_config

ORG, NS, ITEM = "acme", "docs", "runbooks/restart.md"
MIRROR = "acl-" + "1" * 24
SHARED = "11111111-1111-4111-8111-111111111111"
PERSONAL = "22222222-2222-4222-8222-222222222222"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ANA = ReaderIdentity("ana", frozenset({"ana@example.com"}), frozenset({"example.com"}))
BOB = ReaderIdentity("bob", frozenset({"bob@example.com"}), frozenset())
ENG = "eng@example.com"


def _auth(roles: tuple[Role, ...], *, org: str = ORG, namespaces=(NS,), session="sid") -> AuthInfo:
    return AuthInfo(
        subject="admin",
        org=org,
        namespaces=namespaces,
        roles=roles,
        session_id=session,
        is_service_account=False,
    )


NAMESPACE_ADMIN = _auth((Role.ADMIN,))
# Wielded only on a token its principal uses outside a third-party sign-in session.
PLATFORM_ADMIN = _auth((Role.PLATFORM_ADMIN,), org="*", namespaces=("*",), session="")


def _source(source_id: str, *, owner: str = "", mode: str = "shared", **extra) -> dict:
    return {
        "namespace": NS,
        "name": "src-" + source_id[:4],
        "credential_mode": mode,
        "source_id": source_id,
        "owner_subject": owner,
        "worker_subject": "",
        **extra,
    }


def _doc(namespace: str, uri: str, access: AccessList | None = None) -> dict:
    return {
        "org": ORG,
        "namespace": namespace,
        "source_uri": uri,
        "title": "secret title",
        "revision": 0,
        "superseded_at": None,
        "access_json": to_json(access) if access is not None else "",
    }


class World(SimpleNamespace):
    """The registry, documents, listings, memberships, identities and grants one test
    sets, and the mocks that serve them."""

    def doc(self, namespace: str, uri: str, access: AccessList | None = None) -> None:
        self.docs[(namespace, uri)] = _doc(namespace, uri, access)

    def copy(self, source_id: str, access: AccessList) -> str:
        uri = mirror_uri(ITEM, source_id)
        self.doc(MIRROR, uri, access)
        return uri


@pytest.fixture
def world(monkeypatch):
    w = World(
        auth=NAMESPACE_ADMIN,
        sources=[_source(SHARED), _source(PERSONAL, owner="lee", mode="connected")],
        docs={},
        listings={
            (MIRROR, SHARED): NOW - timedelta(minutes=5),
            (MIRROR, PERSONAL): NOW - timedelta(minutes=5),
        },
        members=[],
        readers={"ana@example.com": ANA, "bob@example.com": BOB},
        # Direct grants on NS, and the creator each service account reads through.
        grants={"ana": Role.VIEWER},
        creators={},
        org_admins=set(),
        restricted=set(),
        repositories=set(),
        configured=set(),
    )

    async def metadata(org, pairs):
        assert org == ORG
        return [dict(w.docs[p]) for p in pairs if p in w.docs]

    async def listings(org, pairs):
        return [
            {"namespace": ns, "source_id": sid, "started_at": w.listings[ns, sid]}
            for ns, sid in pairs
            if (ns, sid) in w.listings
        ]

    async def group_members(org, groups):
        return [
            dict(m) for m in w.members if (m["namespace"], m["source_id"], m["group"]) in groups
        ]

    async def resolve_reader(org, principal):
        # As the resolver answers: an address no account ties to is itself, with nothing
        # verified; None where a test ties it to more than one account.
        if principal in w.readers:
            return w.readers[principal]
        return ReaderIdentity(principal, frozenset(), frozenset())

    async def grant_role(org, namespace, subject):
        assert namespace == NS
        return w.grants.get(subject)

    async def creator(org, subject, **_):
        return w.creators.get(subject)

    w.metadata = AsyncMock(side_effect=metadata)
    w.listings_read = AsyncMock(side_effect=listings)
    w.group_members = AsyncMock(side_effect=group_members)
    w.grant_role = AsyncMock(side_effect=grant_role)
    w.resolve_reader = AsyncMock(side_effect=resolve_reader)
    w.admins = AsyncMock(side_effect=lambda org: set(w.org_admins))
    w.directory = SimpleNamespace(
        is_restricted=AsyncMock(side_effect=lambda org, ns: ns in w.restricted),
        is_repository=AsyncMock(side_effect=lambda org, ns, **_: ns in w.repositories),
        code_entry=lambda org, ns: object() if ns in w.configured else None,
    )
    monkeypatch.setattr(ae, "current_auth", lambda: w.auth)
    monkeypatch.setattr(ae.settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(ae.settings, "knowledge_source_worker_copies_enabled", False)
    monkeypatch.setattr(ae.settings, "platform_admins", "")
    monkeypatch.setattr(ae.org_admins, "admins", w.admins)
    monkeypatch.setattr(ae, "directory", lambda: w.directory)
    monkeypatch.setattr(ae.source_access, "now", lambda: NOW)
    monkeypatch.setattr(ae.pg, "enabled", lambda: False)
    monkeypatch.setattr(
        ae.store, "active_sources", AsyncMock(side_effect=lambda *a, **k: w.sources)
    )
    monkeypatch.setattr(
        ae.mirrors_repo, "mirrors_of", AsyncMock(return_value={MIRROR: NS, "acl-other": "ops"})
    )
    monkeypatch.setattr(ae.store, "metadata", w.metadata)
    monkeypatch.setattr(ae.store, "listings", w.listings_read)
    monkeypatch.setattr(ae.store, "group_members", w.group_members)
    monkeypatch.setattr(ae, "resolve_reader", w.resolve_reader)
    monkeypatch.setattr(ae, "canonical_subject", AsyncMock(side_effect=lambda org, s: s.lower()))
    monkeypatch.setattr(authz, "grant_role_for", w.grant_role)
    monkeypatch.setattr(service_accounts, "inheriting_creator", AsyncMock(side_effect=creator))
    fail_closed.reset()
    return w


async def explain(
    principal: str, item: str = ITEM, namespace: str = NS
) -> KnowledgeAccessExplainOutput:
    return await ae.handle_knowledge_access_explain(
        KnowledgeAccessExplainInput(org=ORG, namespace=namespace, item=item, principal=principal)
    )


def test_the_op_is_a_namespace_admins_and_keeps_no_payload():
    op = knowledge_access_explain
    assert op.required_role is Role.ADMIN
    assert not op.read_only
    assert op.idempotent
    assert op.retains_no_payload
    assert not op.replays
    assert set(KnowledgeAccessExplainOutput.model_fields) == {"reads", "codes"}


async def test_a_personal_copy_answers_a_namespace_admin_as_a_missing_item(world):
    world.copy(PERSONAL, AccessList(owner="lee", emails=("ana@example.com",)))

    personal = await explain("ana@example.com")
    personal_reads = world.metadata.await_args_list
    world.metadata.reset_mock()
    missing = await explain("ana@example.com", item="runbooks/absent.md")

    assert personal.model_dump_json() == missing.model_dump_json()
    assert personal == KnowledgeAccessExplainOutput(reads=False, codes=["item_not_found"])
    # The personal copy's address is never read, so the two cost the same reads.
    assert [c.args[1] for c in personal_reads] == [[(NS, ITEM), (MIRROR, mirror_uri(ITEM, SHARED))]]
    absent = "runbooks/absent.md"
    assert [c.args[1] for c in world.metadata.await_args_list] == [
        [(NS, absent), (MIRROR, mirror_uri(absent, SHARED))]
    ]
    world.resolve_reader.assert_not_awaited()
    world.grant_role.assert_not_awaited()


async def test_a_platform_admin_explains_a_personal_copy(world):
    world.auth = PLATFORM_ADMIN
    world.copy(PERSONAL, AccessList(owner="Lee", emails=("ana@example.com",)))
    world.readers["lee@example.com"] = ReaderIdentity(
        "lee", frozenset({"lee@example.com"}), frozenset()
    )
    world.grants["lee"] = Role.WRITER

    assert await explain("lee@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_owner"]
    )
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_email"]
    )

    # A platform_admin in a third-party client's session is wielded as no more than writer.
    world.auth = _auth((Role.PLATFORM_ADMIN,), org="*", namespaces=("*",))
    assert await explain("lee@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["item_not_found"]
    )


async def test_a_shared_copy_is_explained_by_grant_and_list(world):
    world.copy(SHARED, AccessList(emails=("ana@example.com",)))

    ana = await explain("ana@example.com")
    bob = await explain("bob@example.com")

    assert ana == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_email"]
    )
    assert bob == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant", "not_listed"]
    )
    assert "secret" not in ana.model_dump_json() + bob.model_dump_json()


async def test_the_namespaces_own_document_needs_only_the_grant(world):
    world.doc(NS, ITEM)

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )
    assert await explain("bob@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )


@pytest.mark.parametrize(
    "mirrors",
    [
        pytest.param({"crs-" + "1" * 24: NS}, id="a code store is no mirror"),
        pytest.param({MIRROR: NS, "acl-" + "2" * 24: NS}, id="two live mirrors"),
    ],
)
async def test_no_copy_is_explained_while_the_namespace_has_no_single_live_mirror(
    world, monkeypatch, mirrors
):
    """No read binds a copy while the namespace has no single live mirror, so a document
    stored where a source's copy would be adds nothing to the answer."""
    monkeypatch.setattr(ae.mirrors_repo, "mirrors_of", AsyncMock(return_value=mirrors))
    world.doc(NS, ITEM)
    for name in mirrors:
        world.doc(name, mirror_uri(ITEM, SHARED), AccessList(emails=("bob@example.com",)))

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )
    assert await explain("bob@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )


async def test_a_mirror_written_deleted_leaves_the_live_one_its_copy(world, monkeypatch):
    """Only the live mirrors of the namespace are counted: one written deleted beside the
    live one leaves the copy in the live one explained."""

    async def mirrors_of(org, namespaces, *, live_only=False):
        return {MIRROR: NS} if live_only else {MIRROR: NS, "acl-" + "2" * 24: NS}

    monkeypatch.setattr(ae.mirrors_repo, "mirrors_of", mirrors_of)
    world.copy(SHARED, AccessList(emails=("ana@example.com",)))

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_email"]
    )


async def test_a_listed_but_ungranted_person_does_not_read(world):
    world.copy(SHARED, AccessList(domains=("example.com",)))

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_domain", "not_discoverable"]
    )
    world.grants.clear()
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant", "listed_domain", "not_discoverable"]
    )


async def test_a_copy_search_leaves_out_is_explained_as_not_discoverable(world):
    """Fails when an org-wide or link-shared copy of a source that does not set
    `discover_org_wide` is explained without `not_discoverable` to a person its list
    admits by a domain or `anyone` entry alone, or with it to a person a named entry
    admits, to any person on a source that sets the switch, or for a copy shared so anyone
    may find it. `reads` stays as the list decides."""
    world.copy(SHARED, AccessList(emails=("bob@example.com",), domains=("example.com",)))
    world.grants["bob"] = Role.VIEWER
    hidden = KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_domain", "not_discoverable"]
    )

    assert await explain("ana@example.com") == hidden
    assert await explain("bob@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_email"]
    )
    world.sources = [_source(SHARED, discover_org_wide=True)]
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_domain"]
    )
    world.sources = [_source(SHARED)]
    # The server reads this source itself, so an unclassed `anyone` share is public.
    world.copy(SHARED, AccessList(anyone=True))
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "anyone"]
    )
    world.copy(SHARED, AccessList(anyone=True, discoverability="link"))
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "anyone", "not_discoverable"]
    )


async def test_a_namespace_is_its_owners_own_without_a_grant(world):
    home = personal_name(ORG, "user:ana")
    world.readers["user:ana"] = ReaderIdentity("user:ana", frozenset(), frozenset())
    world.sources = []
    world.docs[(home, ITEM)] = _doc(home, ITEM)

    answer = await ae.handle_knowledge_access_explain(
        KnowledgeAccessExplainInput(org=ORG, namespace=home, item=ITEM, principal="user:ana")
    )

    assert answer == KnowledgeAccessExplainOutput(reads=True, codes=["namespace_grant"])
    world.grant_role.assert_not_awaited()


async def test_group_evidence_is_judged_by_its_read_time(world):
    world.copy(SHARED, AccessList(groups=(ENG,)))
    member = {
        "namespace": MIRROR,
        "source_id": SHARED,
        "group": ENG,
        "members": ["Ana@Example.com"],
        "read_at": NOW - timedelta(minutes=1),
        "deleted": False,
    }
    world.members = [member]
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_group"]
    )

    world.members = [{**member, "read_at": NOW - timedelta(hours=2)}]
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "membership_stale", "not_listed"]
    )

    world.members = [{**member, "deleted": True}]
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "not_listed"]
    )


async def test_a_list_past_its_bound_or_unread_admits_nobody(world):
    world.copy(SHARED, AccessList(emails=("ana@example.com",)))
    world.listings[(MIRROR, SHARED)] = NOW - timedelta(hours=2)
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "list_stale"]
    )

    del world.listings[(MIRROR, SHARED)]
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "list_stale"]
    )

    world.listings[(MIRROR, SHARED)] = NOW
    world.copy(SHARED, AccessList(unread=True))
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "list_unread"]
    )


async def test_a_crawl_listing_of_an_earlier_generation_is_stale(world, monkeypatch):
    world.sources = [_source(SHARED, mode="crawl")]
    world.copy(SHARED, AccessList(anyone=True))
    registration = SimpleNamespace(source_id=SHARED, access="mirrored", crawl_generation=3)
    monkeypatch.setattr(ae.source_store, "latest_source", AsyncMock(return_value=registration))

    async def listings(org, pairs):
        return [
            {"namespace": MIRROR, "source_id": SHARED, "started_at": NOW, "crawl_generation": 2}
        ]

    world.listings_read.side_effect = listings
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "list_stale"]
    )
    registration.crawl_generation = 2
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "anyone"]
    )


async def test_an_assigned_copy_is_judged_by_its_own_lists_read_time(world, monkeypatch):
    world.sources = [_source(SHARED, mode="worker", worker_subject="sa:fleet:scout")]
    registration = SimpleNamespace(source_id=SHARED, access="mirrored")
    monkeypatch.setattr(ae.source_store, "latest_source", AsyncMock(return_value=registration))
    monkeypatch.setattr(ae, "decode_assigned_source", lambda source: ("config", ()))
    monkeypatch.setattr(ae, "assigned_bound_s", lambda config: 600)
    checked = (NOW - timedelta(minutes=5)).isoformat()
    world.copy(SHARED, AccessList(emails=("ana@example.com",), checked_at=checked))

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_email"]
    )
    world.listings_read.assert_awaited_once_with(ORG, [])

    old = (NOW - timedelta(minutes=15)).isoformat()
    world.copy(SHARED, AccessList(emails=("ana@example.com",), checked_at=old))
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "list_stale"]
    )


async def test_a_bot_reads_only_an_open_list(world):
    world.copy(SHARED, AccessList(emails=("ana@example.com",)))
    world.grants["sa:fleet:scout"] = Role.VIEWER

    assert await explain("sa:fleet:scout") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "not_a_person", "not_listed"]
    )

    world.copy(SHARED, AccessList(anyone=True))
    assert await explain("sa:fleet:scout") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "not_a_person", "anyone"]
    )
    world.admins.assert_not_awaited()


async def test_an_address_of_several_accounts_is_judged_for_none_of_them(world):
    world.readers["shared@example.com"] = None  # tied to more than one account
    world.doc(NS, ITEM)
    world.copy(SHARED, AccessList(anyone=True))
    world.grants["shared@example.com"] = Role.VIEWER

    assert await explain("shared@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["identity_ambiguous"]
    )
    world.grant_role.assert_not_awaited()
    world.listings_read.assert_not_awaited()


async def test_an_org_admin_reads_a_namespace_with_no_grant_as_the_gate_admits(world):
    world.doc(NS, ITEM)
    world.readers["olu@example.com"] = ReaderIdentity(
        "olu", frozenset({"olu@example.com"}), frozenset()
    )
    world.org_admins.add("olu")

    assert await explain("olu@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["org_admin"]
    )

    world.restricted.add(NS)
    assert await explain("olu@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    world.restricted.clear()
    world.repositories.add(NS)
    assert await explain("olu@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )

    # A grant is the reason given first, and then no admin role is read.
    world.admins.reset_mock()
    world.grants["olu"] = Role.VIEWER
    assert await explain("olu@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )
    world.admins.assert_not_awaited()


# Namespaces the gate treats apart: plain, restricted, a registered repository, a
# restricted repository the deployment configures, and a shared collection.
VAULT, REPO, PRIVATE_REPO, TEAM = "vault", "code-team", "code-private", "col-team"
GATED = (NS, VAULT, REPO, PRIVATE_REPO, TEAM)
# Each person's login handle and the role their sign-in carries: `gia` holds a direct
# viewer grant on every namespace, `nil` nothing.
PEOPLE = {
    "gia": Role.WRITER,
    "nil": Role.WRITER,
    "olu": Role.ORG_ADMIN,
    "pat": Role.PLATFORM_ADMIN,
}


@pytest.mark.parametrize("serve", [True, False])
async def test_the_namespace_leg_admits_whom_the_gate_admits_a_sign_in_of(
    world, monkeypatch, serve
):
    """`reads` on each namespace's own document is the gate's answer to the person's
    sign-in at viewer, over the same directory, grants and roles."""
    private = repo_config(
        org=ORG, namespace=PRIVATE_REPO, classification="restricted", org_readable=False
    )
    monkeypatch.setattr(
        repos, "config_entry", lambda org, ns: private if (org, ns) == (ORG, PRIVATE_REPO) else None
    )
    monkeypatch.setattr(repos, "configured_repos", lambda: [private])
    monkeypatch.setattr(
        namespace_classification, "restricted_set", AsyncMock(return_value=frozenset({VAULT}))
    )
    monkeypatch.setattr(
        repo_registry, "registered", AsyncMock(side_effect=lambda org, ns, **_: ns == REPO)
    )
    monkeypatch.setattr(
        authz,
        "grant_role_for",
        AsyncMock(side_effect=lambda org, ns, s: Role.VIEWER if s == "gia" else None),
    )
    monkeypatch.setattr(sharing, "tree", AsyncMock(return_value=sharing.Tree(parent={TEAM: ""})))
    monkeypatch.setattr(sharing, "groups_of", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        grant_cache,
        "grant_map",
        AsyncMock(
            side_effect=lambda org, s: grant_cache.GrantMap(
                {TEAM: grant_rank("viewer")} if s == "gia" else {}
            )
        ),
    )
    monkeypatch.setattr(ae, "directory", namespace_directory.directory)
    monkeypatch.setattr(ae.settings, "restricted_serve", serve)
    monkeypatch.setattr(ae.settings, "platform_admins", "pat@example.com")
    world.sources = []
    world.org_admins.add("olu")
    for ns in GATED:
        world.doc(ns, ITEM)

    for handle, role in PEOPLE.items():
        address = f"{handle}@example.com"
        world.readers[address] = ReaderIdentity(handle, frozenset({address}), frozenset())
        # A sign-in names the restricted namespaces its person holds a direct grant on.
        sign_in = AuthInfo(
            subject=handle,
            org=ORG,
            namespaces=(VAULT, PRIVATE_REPO) if handle == "gia" else (),
            roles=(role,),
            session_id="sid",
            first_party=True,
            is_service_account=False,
        )
        for ns in GATED:
            try:
                await authz.check_authorized(sign_in, Role.VIEWER, ORG, ns)
            except PermissionError:
                admitted = False
            else:
                admitted = True
            answer = await explain(address, namespace=ns)
            assert answer.reads is admitted, (handle, ns, answer.codes)


async def test_an_org_admin_named_in_another_case_is_one(world):
    world.doc(NS, ITEM)
    world.org_admins.add("Olu")

    # A handle as typed, and the handle a verified email ties to, in another case each.
    world.readers["olu@example.com"] = ReaderIdentity(
        "olu", frozenset({"olu@example.com"}), frozenset()
    )
    for principal in ("OLU", "olu@example.com"):
        assert await explain(principal) == KnowledgeAccessExplainOutput(
            reads=True, codes=["org_admin"]
        )


async def test_a_platform_admin_the_deployment_names_reads_with_no_grant(world, monkeypatch):
    world.doc(NS, ITEM)
    world.readers["pat@example.com"] = ReaderIdentity(
        "pat", frozenset({"pat@example.com"}), frozenset()
    )
    # An address no account verifies is no platform admin, whatever the list says.
    monkeypatch.setattr(ae.settings, "platform_admins", "Pat@example.com, zed@example.com")
    world.repositories.add(NS)

    assert await explain("pat@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["platform_admin"]
    )
    assert await explain("zed@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    world.restricted.add(NS)
    assert await explain("pat@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    # A restricted repository the deployment configures is a platform admin's to read.
    world.configured.add(NS)
    assert await explain("pat@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["platform_admin"]
    )


async def test_a_handle_on_the_platform_admin_list_is_told_only_for_a_person_of_the_org(
    world, monkeypatch
):
    world.doc(NS, ITEM)
    world.readers["pat@example.com"] = ReaderIdentity(
        "pat", frozenset({"pat@example.com"}), frozenset()
    )
    monkeypatch.setattr(ae.settings, "platform_admins", "ops, pat")

    # `ops` has no account in the org: a namespace admin cannot test it against the list.
    assert await explain("ops") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    # A person of the org whose handle the list names is told.
    assert await explain("pat@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["platform_admin"]
    )

    world.auth = PLATFORM_ADMIN
    assert await explain("ops") == KnowledgeAccessExplainOutput(
        reads=True, codes=["platform_admin"]
    )


async def test_an_admin_role_read_that_failed_refuses(world):
    world.doc(NS, ITEM)
    world.admins.side_effect = RuntimeError("store down")

    with pytest.raises(BackendUnavailableError):
        await explain("bob@example.com")


async def test_an_unread_classification_or_repository_entry_refuses(world):
    world.doc(NS, ITEM)
    world.directory.is_restricted.side_effect = ClassificationUnavailable("store down")
    with pytest.raises(BackendUnavailableError):
        await explain("bob@example.com")

    # The repository entry decides only an org admin's answer.
    world.directory.is_restricted.side_effect = lambda org, ns: False
    world.directory.is_repository.side_effect = ClassificationUnavailable("store down")
    assert await explain("bob@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    world.org_admins.add("bob")
    with pytest.raises(BackendUnavailableError):
        await explain("bob@example.com")


async def test_a_restricted_namespace_counts_only_a_direct_grant(world, monkeypatch):
    world.doc(NS, ITEM)
    world.creators["sa:fleet:scout"] = "ana"

    # A service account reads through its creator's grant, but not on a restricted namespace.
    assert await explain("sa:fleet:scout") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )
    world.restricted.add(NS)
    assert await explain("sa:fleet:scout") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )

    # With restricted reads switched off, nobody reads one.
    monkeypatch.setattr(ae.settings, "restricted_serve", False)
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )


async def test_a_collection_is_read_through_a_groups_or_everyones_grant_above_it(
    world, monkeypatch
):
    team, parent = "col-team", "col-eng"
    world.sources = []
    world.doc(team, ITEM)
    world.readers["cy@example.com"] = ReaderIdentity("cy", frozenset(), frozenset())
    world.org_admins.add("cy")
    ranks = {"group:eng": {parent: 1}, "everyone": {}}
    monkeypatch.setattr(
        sharing, "tree", AsyncMock(return_value=sharing.Tree(parent={team: parent, parent: ""}))
    )
    monkeypatch.setattr(
        sharing,
        "groups_of",
        AsyncMock(side_effect=lambda org, s: ["group:eng"] if s == "ana" else []),
    )
    monkeypatch.setattr(
        grant_cache,
        "grant_map",
        AsyncMock(side_effect=lambda org, s: grant_cache.GrantMap(dict(ranks.get(s, {})))),
    )

    # ana's group holds viewer on the collection above; bob holds nothing.
    assert await explain("ana@example.com", namespace=team) == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )
    assert await explain("bob@example.com", namespace=team) == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    # An org admin reads no collection without a grant; a platform admin reads any.
    assert await explain("cy@example.com", namespace=team) == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant"]
    )
    world.admins.assert_not_awaited()
    world.readers["pat@example.com"] = ReaderIdentity(
        "pat", frozenset({"pat@example.com"}), frozenset()
    )
    monkeypatch.setattr(ae.settings, "platform_admins", "pat@example.com")
    assert await explain("pat@example.com", namespace=team) == KnowledgeAccessExplainOutput(
        reads=True, codes=["platform_admin"]
    )

    ranks["everyone"] = {team: 1}
    assert await explain("bob@example.com", namespace=team) == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )


async def test_a_person_with_no_verified_email_matches_no_email_entry(world):
    world.copy(SHARED, AccessList(emails=("cy@example.com",)))
    world.readers["cy@example.com"] = ReaderIdentity("cy", frozenset(), frozenset())
    world.grants["cy"] = Role.VIEWER

    assert await explain("cy@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "no_verified_email", "not_listed"]
    )
    world.group_members.assert_not_awaited()


async def test_a_removed_postgres_head_is_no_item(world, monkeypatch):
    world.copy(SHARED, AccessList(anyone=True))
    pair = (MIRROR, mirror_uri(ITEM, SHARED))
    head = ae.store.ReadHead(world.docs[pair], Serving(True, 0, None, None))
    monkeypatch.setattr(ae.pg, "enabled", lambda: True)
    monkeypatch.setattr(ae.store, "heads", AsyncMock(return_value={pair: head}))

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["item_not_found"]
    )

    serving = ae.store.ReadHead(world.docs[pair], Serving(False, 0, None, None))
    ae.store.heads.return_value = {pair: serving}
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "anyone"]
    )


async def test_a_grant_read_that_failed_refuses_rather_than_answer_no_grant(world):
    world.copy(SHARED, AccessList(emails=("ana@example.com",)))

    async def unreadable(org, namespace, subject):
        fail_closed.note_unreadable()

    world.grant_role.side_effect = unreadable
    with pytest.raises(BackendUnavailableError):
        await explain("ana@example.com")


async def test_a_membership_read_that_failed_refuses(world):
    world.copy(SHARED, AccessList(groups=(ENG,)))
    world.group_members.side_effect = RuntimeError("store down")

    with pytest.raises(BackendUnavailableError) as raised:
        await explain("ana@example.com")
    assert "store down" not in str(raised.value)


async def test_a_workers_copy_for_its_owner_admits_no_one_else(world, monkeypatch):
    world.auth = PLATFORM_ADMIN
    world.sources = [_source(PERSONAL, owner="lee", mode="worker")]
    world.copy(PERSONAL, AccessList(anyone=True))
    world.readers["lee@example.com"] = ReaderIdentity(
        "lee", frozenset({"lee@example.com"}), frozenset()
    )
    world.grants["lee"] = Role.VIEWER

    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "not_listed"]
    )
    # A worker classes its lists, so its unclassed `anyone` share is link-shared, which
    # search and listing leave out, as for any other reader its list names by no entry.
    assert await explain("lee@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "anyone", "not_discoverable"]
    )


# A source assigned to a worker subject, whose copies live at copy addresses.
ASSIGNED = "33333333-3333-4333-8333-333333333333"
COPY = assigned_uri(ASSIGNED, "doc-1")


@pytest.fixture
def stamped(monkeypatch):
    """Keep, as a process keeps them, the namespace's stamps: `ASSIGNED` verified at the
    time given, judged at `NOW`."""
    monkeypatch.setattr(copy_freshness, "utc_now", lambda: NOW)

    def stamp(at: datetime) -> None:
        copy_freshness._cache.put((ORG, NS), (copy_freshness.SourceStamp(ASSIGNED, at),))

    return stamp


async def test_a_copy_every_read_withholds_admits_nobody(world, stamped):
    """Fails when the namespace's own copy of a source unverified past the bound is
    explained as read, or without `copy_withheld`, though every read leaves it out."""
    world.doc(NS, COPY)
    stamped(NOW - timedelta(seconds=copy_freshness.bound_seconds() + 1))

    assert await explain("ana@example.com", item=COPY) == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "copy_withheld"]
    )
    assert await explain("bob@example.com", item=COPY) == KnowledgeAccessExplainOutput(
        reads=False, codes=["no_namespace_grant", "copy_withheld"]
    )
    assert await copy_freshness.hidden(ORG, NS, COPY)


async def test_a_stamp_exactly_at_the_bound_is_served(world, stamped):
    """Fails when explain withholds a copy whose stamp is exactly at the bound, which a
    read serves, or serves one a moment past it, which a read leaves out."""
    world.doc(NS, COPY)
    at_bound = NOW - timedelta(seconds=copy_freshness.bound_seconds())

    stamped(at_bound)
    assert await explain("ana@example.com", item=COPY) == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )
    stamped(at_bound - timedelta(microseconds=1))
    assert await explain("ana@example.com", item=COPY) == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "copy_withheld"]
    )


async def test_a_copy_within_the_bound_and_an_ordinary_address_are_explained_as_before(
    world, stamped, monkeypatch
):
    """Fails when a copy verified within the bound loses its answer, or when an item that
    is no copy address costs a stamps read."""
    world.doc(NS, COPY)
    stamped(NOW - timedelta(hours=1))
    assert await explain("ana@example.com", item=COPY) == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant"]
    )

    stamps = AsyncMock(return_value={})
    monkeypatch.setattr(copy_freshness, "stamps", stamps)
    world.doc(NS, ITEM)
    world.copy(SHARED, AccessList(emails=("ana@example.com",)))
    assert await explain("ana@example.com") == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "listed_email"]
    )
    stamps.assert_not_awaited()


async def test_a_mirrored_copy_is_judged_by_its_list_while_the_namespace_copy_is_withheld(
    world, stamped, monkeypatch
):
    """A source switched to mirrored access leaves its copy in the namespace, withheld
    until it is retired, and keeps a copy in the mirror, which a read serves by its list.
    Fails when explain withholds the mirrored copy too, or counts the namespace's."""
    world.sources = [_source(ASSIGNED, mode="worker", worker_subject="sa:fleet:scout")]
    registration = SimpleNamespace(source_id=ASSIGNED, access="mirrored")
    monkeypatch.setattr(ae.source_store, "latest_source", AsyncMock(return_value=registration))
    monkeypatch.setattr(ae, "decode_assigned_source", lambda source: ("config", ()))
    monkeypatch.setattr(ae, "assigned_bound_s", lambda config: 600)
    world.doc(NS, COPY)
    stamped(copy_freshness.SWITCHED_STAMP)
    checked = (NOW - timedelta(minutes=5)).isoformat()
    mirrored = mirror_uri(COPY, ASSIGNED)
    world.doc(MIRROR, mirrored, AccessList(emails=("ana@example.com",), checked_at=checked))

    assert await explain("ana@example.com", item=COPY) == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "copy_withheld", "listed_email"]
    )
    assert not await copy_freshness.hidden(ORG, MIRROR, mirrored)

    old = (NOW - timedelta(minutes=15)).isoformat()
    world.doc(MIRROR, mirrored, AccessList(emails=("ana@example.com",), checked_at=old))
    assert await explain("ana@example.com", item=COPY) == KnowledgeAccessExplainOutput(
        reads=False, codes=["namespace_grant", "copy_withheld", "list_stale"]
    )


async def test_a_namespace_copy_and_its_mirrored_copy_cost_one_stamps_read(world, monkeypatch):
    """Fails when explaining a namespace copy beside its mirrored copy reads the stamps
    more than once, or of the mirror, which holds none, or withholds the mirrored copy
    with the namespace copy a switch left behind."""
    world.doc(NS, COPY)
    world.doc(MIRROR, mirror_uri(COPY, SHARED), AccessList(emails=("ana@example.com",)))
    assigned = AsyncMock(return_value=[])
    switched = AsyncMock(return_value={(NS, ASSIGNED)})
    monkeypatch.setattr(copy_freshness.store, "assigned_in", assigned)
    monkeypatch.setattr(copy_freshness.retirements, "switched_in", switched)

    assert await explain("ana@example.com", item=COPY) == KnowledgeAccessExplainOutput(
        reads=True, codes=["namespace_grant", "copy_withheld", "listed_email"]
    )
    for read in (assigned, switched):
        read.assert_awaited_once()
        assert read.await_args.args == (ORG, [NS])


async def test_unread_stamps_refuse_rather_than_answer_a_code(world, monkeypatch):
    """Fails when stamps that cannot be read answer `reads: true`, or `copy_withheld`,
    which no stamp established, rather than 503, or when the refusal repeats the failure."""
    world.doc(NS, COPY)
    monkeypatch.setattr(copy_freshness, "stamps", AsyncMock(side_effect=RuntimeError("store down")))

    with pytest.raises(BackendUnavailableError) as raised:
        await explain("ana@example.com", item=COPY)
    assert "store down" not in str(raised.value)
