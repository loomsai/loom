"""`namespace.register`'s `classification: "restricted"`: only a person who would pass the
restricted gate at admin once the namespace is restricted turns a registered namespace
that is not a repository's or a tracker's restricted. The row stores it with `private`
visibility and a closed or approval join policy, this process enforces at once, one audit
row names the person and the change is journalled as restrictive. A refusal writes
nothing, and nothing returns the namespace to standard."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError as ModelError

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import governance_journal
from server.core.errors import AuthInsufficientError, ValidationError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.app import namespace as h
from server.operations.base import Role
from server.settings import settings

ORG, NS, ADMIN = "acme", "research", "ada@example.com"


class _Client:
    def __init__(self, existing: dict[str, Any] | None) -> None:
        self.existing = existing
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_one(self, sql: str, params: Any = None) -> Any:
        return self.existing

    async def query_all(self, sql: str, params: Any = None) -> list[Any]:
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        self.inserted.append((table, rows))

    def rows(self) -> list[dict[str, Any]]:
        return [r for t, rows in self.inserted if t == "loom.namespaces" for r in rows]


def _stored(**kw: Any) -> dict[str, Any]:
    return {
        "contact_email": "",
        "password_hash": "",
        "conversation_logging_enabled": False,
        "capture_generation_io": None,
        "coverage_sweep": None,
        "kind": "memory",
        "owner_email": ADMIN,
        "tags": [],
        "classification": "standard",
        "visibility": "private",
        "join_policy": "inherit",
        **kw,
    }


class _World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.client = _Client(_stored())
        self.grants: dict[tuple[str, str, str], Role] = {(ORG, NS, ADMIN): Role.ADMIN}
        self.audits: list[tuple[str, dict[str, Any]]] = []
        self.journal: list[governance_journal.Change] = []

    def row(self, **kw: Any) -> None:
        self.client.existing = _stored(**kw)

    def unregistered(self) -> None:
        self.client.existing = None

    def sign_in(self, **kw: Any) -> None:
        claims: dict[str, Any] = {
            "subject": ADMIN,
            "org": ORG,
            "namespaces": (NS,),
            "roles": (Role.ADMIN,),
            "is_service_account": False,
        }
        set_current_auth(AuthInfo(**(claims | kw)))

    def restrict(self, **kw: Any) -> Any:
        return h.handle_namespace_register(
            NamespaceRegisterInput(
                org=ORG, namespace=NS, owner_email=ADMIN, classification="restricted", **kw
            )
        )

    def classifications(self) -> list[str]:
        return [str(r["classification"]) for r in self.client.rows()]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    w = _World(monkeypatch)
    monkeypatch.setattr(h, "get_client", lambda: w.client)
    monkeypatch.setattr(h, "resolve_subject", lambda: ADMIN)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset())

    async def grant(org: str, ns: str, subject: str) -> Role | None:
        return w.grants.get((org, ns, subject))

    monkeypatch.setattr(authz, "grant_role_for", grant)

    async def emit(event: str, **kw: Any) -> None:
        w.audits.append((event, kw))

    monkeypatch.setattr(h.audit, "emit", emit)

    async def record(changes: list[governance_journal.Change], **_: Any) -> None:
        w.journal.extend(changes)

    async def held(table: str, keyed: Any, pg_conn: Any, stored: Any) -> list[dict[str, Any]]:
        row = w.client.existing
        return [] if row is None else [{"org": ORG, "namespace": NS, **row}]

    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(governance_journal, "_held", held)
    w.sign_in()
    yield w
    nc.reset()
    set_current_auth(None)


async def test_a_person_with_a_direct_admin_grant_restricts_the_namespace(world: _World) -> None:
    out = await world.restrict()

    (row,) = world.client.rows()
    assert (row["classification"], row["visibility"], row["join_policy"]) == (
        "restricted",
        "private",
        "approval",
    )
    assert out.classification == "restricted"
    assert nc.is_restricted_cached(ORG, NS)
    ((event, audit),) = [a for a in world.audits if a[0] == "namespace.classification"]
    assert audit["namespace"] == NS and audit["actor"].endswith(ADMIN)
    assert audit["subject"] == {"from": "standard", "to": "restricted", "join_policy": "approval"}
    restrictive = [c for c in world.journal if c.effect == "restrictive"]
    ((change,),) = [[c for c in restrictive]]
    ((written,),) = [change.body["rows"]]
    assert (change.namespace, change.filed_on) == (NS, "namespace")
    assert written["fields"]["classification"] == {"old": "standard", "new": "restricted"}


async def test_a_closed_join_policy_stays_closed(world: _World) -> None:
    world.row(join_policy="closed")

    await world.restrict()

    (row,) = world.client.rows()
    assert (row["classification"], row["join_policy"]) == ("restricted", "closed")


async def test_restricting_again_changes_nothing_and_a_later_write_keeps_it(
    world: _World,
) -> None:
    world.row(classification="restricted", join_policy="approval")
    nc._cache[ORG] = (1e12, frozenset({NS}))

    out = await world.restrict()
    later = await h.handle_namespace_register(
        NamespaceRegisterInput(org=ORG, namespace=NS, owner_email=ADMIN, description="notes")
    )

    assert out.classification == later.classification == "restricted"
    assert world.classifications() == ["restricted", "restricted"]
    assert not [a for a in world.audits if a[0] == "namespace.classification"]
    assert not [c for c in world.journal if c.effect == "restrictive"]


@pytest.mark.parametrize("stored", ["inherit", "open"])
async def test_a_settings_write_to_a_row_restricted_before_keeps_its_join_policy(
    world: _World, stored: str
) -> None:
    """Fails when a settings write to a row another writer restricted (a tracker
    mapping, a repository's access) changes its join policy: only the write that
    restricts the row closes it, and a later write carries the policy forward or takes
    the one it sends, as for any row."""
    world.row(classification="restricted", join_policy=stored)
    nc._cache[ORG] = (1e12, frozenset({NS}))

    await h.handle_namespace_register(
        NamespaceRegisterInput(org=ORG, namespace=NS, owner_email=ADMIN, description="notes")
    )
    await h.handle_namespace_register(
        NamespaceRegisterInput(org=ORG, namespace=NS, owner_email=ADMIN, join_policy="open")
    )

    assert [r["join_policy"] for r in world.client.rows()] == [stored, "open"]
    assert world.classifications() == ["restricted", "restricted"]


def test_standard_is_refused_by_the_model() -> None:
    with pytest.raises(ModelError):
        NamespaceRegisterInput(org=ORG, namespace=NS, owner_email=ADMIN, classification="standard")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kind", "reason", "names"),
    [
        ("code", "restrict_repository", "code.repo.set_access"),
        ("tracker", "restrict_tracker", "tracker.source.set_mapping"),
    ],
)
async def test_a_namespace_with_another_writer_of_its_classification_is_refused(
    world: _World, kind: str, reason: str, names: str
) -> None:
    world.row(kind=kind)

    with pytest.raises(ValidationError) as refused:
        await world.restrict()

    assert refused.value.extra["reason"] == reason and names in str(refused.value)
    assert world.client.rows() == [] and world.audits == [] and world.journal == []


async def test_an_unregistered_name_is_refused(world: _World) -> None:
    world.unregistered()

    with pytest.raises(ValidationError) as refused:
        await world.restrict()

    assert refused.value.extra["reason"] == "restrict_unregistered"
    assert world.client.rows() == []


async def test_a_service_account_is_refused(world: _World) -> None:
    world.sign_in(is_service_account=True)

    with pytest.raises(AuthInsufficientError, match="Only a person"):
        await world.restrict()

    assert world.client.rows() == []


async def test_sign_in_off_is_refused(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)

    with pytest.raises(ValidationError) as refused:
        await world.restrict()

    assert refused.value.extra["reason"] == "signed_out"
    assert world.client.rows() == []


async def test_a_token_whose_claim_is_the_wildcard_would_lock_its_person_out(
    world: _World,
) -> None:
    world.sign_in(namespaces=("*",))

    with pytest.raises(AuthInsufficientError) as refused:
        await world.restrict()

    assert refused.value.extra["reason"] == "restrict_would_lock_out"
    assert world.client.rows() == [] and world.audits == [] and world.journal == []


async def test_an_admin_without_a_direct_grant_would_lock_themselves_out(
    world: _World,
) -> None:
    """The flat admin role passes the admin check of a standard row; the restricted gate
    also needs a live direct grant of the person's own."""
    world.grants.clear()

    with pytest.raises(AuthInsufficientError) as refused:
        await world.restrict()

    assert refused.value.extra["reason"] == "restrict_would_lock_out"
    assert world.client.rows() == []


async def test_an_unreadable_classification_refuses_as_the_servers(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock-out check fails closed: its refusal is marked the server's."""

    async def unreadable(org: str, namespace: str) -> bool:
        raise nc.ClassificationUnavailable("directory down")

    monkeypatch.setattr(authz.directory(), "is_restricted", unreadable)
    notes: list[bool] = []
    monkeypatch.setattr(authz, "note_unreadable", lambda: notes.append(True))
    asked = NamespaceRegisterInput(
        org=ORG, namespace=NS, owner_email=ADMIN, classification="restricted"
    )

    with pytest.raises(AuthInsufficientError) as refused:
        await h.admit_restrict(asked, _stored())

    assert refused.value.extra["reason"] == "restrict_would_lock_out" and notes


def test_mcp_refuses_the_restriction_and_names_the_cli() -> None:
    """Without the field, `namespace.register` over MCP is unchanged."""
    from server.identity.api.ops_namespace import namespace_register
    from server.transport import mcp_op

    assert namespace_register.person_fields is not None
    sent = NamespaceRegisterInput(
        org=ORG, namespace=NS, owner_email=ADMIN, classification="restricted"
    )
    assert "classification" in namespace_register.person_fields(sent)
    plain = NamespaceRegisterInput(org=ORG, namespace=NS, owner_email=ADMIN)
    assert "classification" not in namespace_register.person_fields(plain)
    instead = mcp_op.person_field_refusal("namespace.register", ("classification",))["instead"]
    assert "loom namespace set <namespace> classification=restricted --apply" in instead
