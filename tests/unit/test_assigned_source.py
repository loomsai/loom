"""knowledge.source.worker_assign: a namespace administrator assigns a document source to
a worker subject. Who may assign, where, what a change keeps, and that every path built
for a person's sealed worker registration refuses the row."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import itertools
import json
import re
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.auth import agents, claim_codes, machines
from server.auth.context import current_auth
from server.core.errors import LoomServerError, classified, handler_failure_detail
from server.core.naming import is_mirror_name
from server.identity.api.models_grants import GrantsCreateOutput, GrantsShareAgentInput
from server.identity.app import agent_shares
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceCheckInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceRemoveInput,
    KnowledgeSourceRotateInput,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceWorkerAssignInput,
    KnowledgeSourceWorkerAssignPreviewInput,
)
from server.knowledge.app import assigned_sources as assigned
from server.knowledge.app import mirrors
from server.knowledge.app import source_retirements as cleanup
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import (
    ASSIGNMENT,
    MAX_ASSIGNED_DOCUMENTS,
    AssignedItem,
    AssignedSourceConfig,
    AssignedSourceRefused,
    assigned_prefix,
    assigned_uri,
    decode_assigned_source,
    encode_assigned_source,
)
from server.knowledge.domain.mcp_worker_source import (
    WorkerSourceRefused,
    decode_worker_source,
    worker_copied,
)
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.sources import (
    MAX_DOCUMENTS_MIGRATION,
    NAMESPACE_ACCESS,
    KnowledgeSource,
)
from server.knowledge.store import source_retirements as retirement_queue
from server.knowledge.store import sources as source_store
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.principals import acting_as, principal

_CREATED = datetime(2026, 1, 2, 3, 4, 5)
ORG = "acme"
WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "sa:host-control"
# A service account that is no agent's, and a namespace no trust made.
SERVICE = "sa:docs-sync"
SHARED = "team-docs"
DIGEST = "ab" * 32
REMOVED_BY = Decided("source_removed")
_MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


def _config(**changes: Any) -> AssignedSourceConfig:
    fields: dict[str, Any] = {
        "version": 1,
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "changed_since": False,
        "max_documents": 2000,
        "paused": False,
    }
    return AssignedSourceConfig(**{**fields, **changes})


def _row(**changes: Any) -> KnowledgeSource:
    return encode_assigned_source(
        org=ORG,
        namespace=HOME,
        name="notes",
        source_id="11111111-2222-4333-8444-555555555555",
        worker_subject=WORKER,
        registrant=HOST,
        access=NAMESPACE_ACCESS,
        config=_config(**changes),
        items=(AssignedItem(id="page-1"), AssignedItem(id="page-2")),
    )


def _body(**changes: Any) -> KnowledgeSourceWorkerAssignInput:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": HOME,
        "name": "notes",
        "worker_subject": WORKER,
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": "page-1"}, {"id": "page-2"}],
    }
    return KnowledgeSourceWorkerAssignInput(**{**fields, **changes})


class _Registry:
    """The store's functions over the latest row per name, the agent homes the directory
    holds, the namespaces an agent has lent, and every row written."""

    def __init__(self) -> None:
        self.rows: dict[str, KnowledgeSource] = {}
        self.written: list[KnowledgeSource] = []
        self.homes = {(HOME, agents.tag("fleet"), WORKER)}
        self.lent: set[tuple[str, str]] = set()
        self.fleet_ready = True
        # Migrations some live process does not run yet, with `fleet_ready`.
        self.fleet_behind: set[int] = set()
        self.fleet_asked: list[int] = []
        self.leases: list[str] = []
        self.granted: list[str] = []
        # The retirement queue by source id, the namespace's live documents (address ->
        # actor and tags), each bulk delete's addresses and audit subject, and whether
        # another holder keeps the source's turn lease.
        self.queue: dict[str, retirement_queue.Retirement] = {}
        self.documents: dict[str, tuple[str, list[str]]] = {}
        self.pages: list[list[str]] = []
        self.audited: list[dict[str, Any]] = []
        self.turn_busy = False

    def put(
        self, source_id: str, *document_ids: str, actor: str = domain.SYNC_WORKER_ACTOR
    ) -> None:
        """Live documents at the source's addresses, tagged with the source's name as a
        copy is."""
        for document_id in document_ids:
            self.documents[assigned_uri(source_id, document_id)] = (actor, ["source:notes"])

    async def assigned_copies(
        self, org: str, namespace: str, source_id: str, after: str, limit: int
    ) -> list[str]:
        prefix = assigned_prefix(source_id)
        return sorted(
            uri
            for uri, (actor, _tags) in self.documents.items()
            if uri.startswith(prefix) and uri > after and actor == domain.SYNC_WORKER_ACTOR
        )[:limit]

    async def count_assigned_copies(self, org: str, namespace: str, source_id: str) -> int:
        return len(await self.assigned_copies(org, namespace, source_id, "", 10**6))

    async def is_agent_home(self, org: str, namespace: str, *, tag: str, agent: str) -> bool:
        return (namespace, tag, agent) in self.homes

    async def trust_made(self, org: str, namespace: str, *, prefix: str, claim_tag: str) -> bool:
        return any(
            home == namespace and tag.startswith(prefix) and tag != claim_tag
            for home, tag, _ in self.homes
        )

    async def lent_by(self, org: str, namespace: str, subject: str) -> bool:
        return (namespace, subject) in self.lent

    async def holds_assigned(self, org: str, namespace: str) -> bool:
        return any(domain.is_assigned(row) and row.active for row in self.rows.values())

    async def get_source(self, org: str, namespace: str, name: str) -> KnowledgeSource | None:
        row = self.rows.get(name)
        return row if row is not None and row.active else None

    async def latest_source(self, org: str, namespace: str, name: str) -> KnowledgeSource | None:
        return self.rows.get(name)

    async def list_sources(self, org: str, namespace: str) -> list[KnowledgeSource]:
        return [row for row in self.rows.values() if row.active]

    async def active_count(self, org: str, namespace: str, **_: Any) -> int:
        return 0

    async def count_documents(self, org: str, namespace: str, tag: str) -> int:
        # As the store counts by tag: every live document of the sync's that carries it,
        # whichever source wrote it.
        return sum(
            1
            for actor, tags in self.documents.values()
            if actor == domain.SYNC_WORKER_ACTOR and tag in tags
        )

    async def read_states(
        self, org: str, namespace: str, names: dict[str, str], **_: Any
    ) -> dict[str, Any]:
        return {}

    async def write_state(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def directory_row(self, org: str, namespace: str) -> Any:
        from server.knowledge.store.sources import DirectoryRow

        # Sign-up writes the namespace itself as its owner.
        claimed = any(home == namespace == owner for home, _, owner in self.homes)
        return DirectoryRow(inactive=False, claimed_at_signup=claimed)

    async def insert_assigned_source(self, src: KnowledgeSource) -> None:
        # The real writer decodes before it writes; a row it would refuse fails here too.
        decode_assigned_source(src)
        self._write(src)

    async def insert_source(self, src: KnowledgeSource) -> None:
        self._write(src)

    def _write(self, src: KnowledgeSource) -> None:
        self.rows[src.name] = src
        self.written.append(src)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> _Registry:
    fake = _Registry()

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        fake.leases.append(namespace)
        yield

    async def no_erasure(org: str, namespace: str, **_: Any) -> None:
        return None

    async def fleet_at(_ch: Any, migration: int) -> bool:
        fake.fleet_asked.append(migration)
        return fake.fleet_ready and migration not in fake.fleet_behind

    async def queue_write(item: retirement_queue.Retirement, *, pending: bool) -> None:
        if pending:
            # The durable request precedes the inactivation it asks for.
            assert fake.rows[item.name].active
            fake.queue[item.source_id] = item
        else:
            fake.queue.pop(item.source_id)

    async def queue_pending(item: retirement_queue.Retirement) -> bool:
        return item.source_id in fake.queue

    async def no_mirror(org: str, namespace: str) -> str:
        return ""

    @contextlib.asynccontextmanager
    async def turn_lease(name: str, **_: Any) -> AsyncIterator[None]:
        if fake.turn_busy:
            raise cleanup.leases.LeaseBusy(name)
        yield

    async def bulk_delete(input: Any, **_: Any) -> None:
        fake.pages.append(list(input.source_uris))
        for uri in input.source_uris:
            del fake.documents[uri]

    async def audit_emit(event: str, **row: Any) -> str:
        fake.audited.append({"event": event, **row})
        return ""

    async def no_push(src: KnowledgeSource) -> None:
        return None

    monkeypatch.setattr(assigned, "store", fake)
    monkeypatch.setattr(source_ops, "store", fake)
    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_ops, "_require_no_erasure", no_erasure)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(assigned.ch, "get_client", lambda: None)
    monkeypatch.setattr(retirement_queue, "write", queue_write)
    monkeypatch.setattr(retirement_queue, "pending", queue_pending)
    # No namespace has a mirror unless a test gives it one.
    monkeypatch.setattr(mirrors, "live_mirror", no_mirror)
    monkeypatch.setattr(cleanup, "store", fake)
    monkeypatch.setattr(cleanup.leases, "cluster_lease", turn_lease)
    monkeypatch.setattr(cleanup.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(cleanup.audit, "emit", audit_emit)
    monkeypatch.setattr("server.knowledge.app.source_push.retire", no_push)
    return fake


@contextlib.contextmanager
def _as(subject: str) -> Iterator[None]:
    with acting_as(principal("admin", subject=subject, namespaces=(HOME,))):
        yield


def _assign(subject: str = HOST, **changes: Any) -> Any:
    async def call() -> Any:
        with _as(subject):
            return await assigned.handle_knowledge_source_worker_assign(_body(**changes))

    return asyncio.run(call())


def _refusal(subject: str = HOST, **changes: Any) -> tuple[int, str]:
    with pytest.raises(LoomServerError) as refused:
        _assign(subject, **changes)
    return refused.value.status_code, refused.value.to_detail()["code"]


def _remove(auth: Any = None, **changes: Any) -> Any:
    """`knowledge.source.remove` of `notes`, as the subject that assigned it unless
    `auth` is another principal."""

    async def call() -> Any:
        caller = principal("admin", subject=HOST, namespaces=(HOME,)) if auth is None else auth
        with acting_as(caller):
            return await source_ops.handle_knowledge_source_remove(
                KnowledgeSourceRemoveInput(
                    org=ORG, namespace=HOME, name="notes", confirm="notes", **changes
                )
            )

    return asyncio.run(call())


# Parts of a field name that would let a registration say where to connect, what to call
# or what to present there.
_FORBIDDEN = re.compile(
    r"url|uri|endpoint|host|address|server|tool|command|arg|header|token|secret|credential|"
    r"password|key|auth|bearer|cookie"
)
_CONFIG_FIELDS = {
    "version",
    "reader",
    "ref",
    "generation",
    "profile_digest",
    "selection",
    "changed_since",
    "max_documents",
    "paused",
    # An int: a mirrored copy's bound, which holds no text.
    "permission_lag_bound_s",
}
_INPUT_FIELDS = (_CONFIG_FIELDS - {"version"}) | {
    "org",
    "namespace",
    "name",
    "worker_subject",
    "items",
    # A closed choice of two words.
    "access",
    # A bool: whether search shows org-wide and link-shared copies.
    "discover_org_wide",
    # At most 64 characters, compared with the hash the server computes and never stored.
    "preview_sha256",
}
# What an endpoint, a tool call and a credential look like.
_CARRIED = ["https://tools.example/mcp", "host.example:8443", "Bearer abc.def-ghi", "a b"]


def test_no_registration_field_can_carry_an_endpoint_a_tool_name_or_a_credential(
    registry: _Registry,
) -> None:
    op = OPERATIONS_BY_NAME["knowledge.source.worker_assign"]
    # A field either model gains is one this test has not judged.
    assert set(AssignedSourceConfig.model_fields) == _CONFIG_FIELDS
    assert set(op.input_model.model_fields) == _INPUT_FIELDS
    assert set(AssignedItem.model_fields) == {"id"}
    for name in _CONFIG_FIELDS | _INPUT_FIELDS:
        assert not _FORBIDDEN.search(name), name
    assert AssignedSourceConfig.model_config["extra"] == "forbid"
    assert AssignedItem.model_config["extra"] == "forbid"
    # Every string of the registration's own config has a closed alphabet, so none holds
    # a URL, a host and port, or a credential; the op refuses each and writes nothing.
    # An item id is not one of them: it is the host's opaque id, free text shown to
    # every reader of the namespace, and only its field name is judged here.
    schema = AssignedSourceConfig.model_json_schema()["properties"]
    strings = {name for name, field in schema.items() if field.get("type") == "string"}
    assert strings == {"reader", "ref", "profile_digest", "selection"}
    for name in sorted(strings):
        assert "pattern" in schema[name] or "enum" in schema[name], name
        for value in _CARRIED:
            try:
                refused = _refusal(**{name: value})
            except pydantic.ValidationError:
                continue  # the wire model's own bound refused it before the handler
            assert refused == (422, "BAD_CONFIG"), (name, value)
    # A sentinel assignment lands, so the refusals above wrote nothing because they
    # were refused.
    assert _assign().created is True
    assert len(registry.written) == 1
    stored = registry.written[0].worker_history
    assert stored is not None and set(domain.json_object(stored.config_json)) == {ASSIGNMENT}


def test_a_worker_subject_cannot_assign_itself(registry: _Registry) -> None:
    assert _refusal(WORKER) == (403, "SOURCE_WORKER_SELF_ASSIGNED")
    assert registry.written == [] and registry.leases == []
    # Another administrator of the same namespace may.
    assert _assign().created is True


@pytest.mark.parametrize(
    ("namespace", "worker"),
    [
        ("team-docs", WORKER),  # a shared namespace
        ("fleet-other", WORKER),  # another agent's home
        ("fleet-scout", "sa:fleet:other"),  # an agent, but not this namespace's
        ("fleet-scout", ""),  # no subject
        ("team-docs", " "),  # a blank one
    ],
)
def test_an_agents_source_lives_only_in_its_own_home(
    registry: _Registry, namespace: str, worker: str
) -> None:
    refused = _refusal(namespace=namespace, worker_subject=worker)
    assert refused == (422, "SOURCE_WORKER_NAMESPACE")
    # The subject and the namespace's name say so; the lease is not taken for it.
    assert registry.written == [] and registry.leases == []


def test_a_service_subject_is_assigned_only_outside_agent_homes(registry: _Registry) -> None:
    """Fails when a subject that is no agent's is accepted in an agent's namespace, or an
    agent's subject in a shared one."""
    # A trust's own subject, a service account and a person: none is an agent's subject,
    # and the namespace is the one a trust made for its agent.
    for subject in ("sa:fleet", SERVICE, "pat@example.com"):
        assert _refusal(worker_subject=subject) == (422, "SOURCE_WORKER_NAMESPACE"), subject
    # The directory row says whose the namespace is, read under the lease the row would
    # be written under; an agent's subject is refused by its name alone.
    assert registry.leases == [HOME] * 3
    assert _refusal(namespace=SHARED) == (422, "SOURCE_WORKER_NAMESPACE")
    # A namespace a trust made and released keeps the trust's tag.
    registry.homes.add(("fleet-retired", agents.tag("fleet"), "sa:fleet:retired"))
    refused = _refusal(namespace="fleet-retired", worker_subject=SERVICE)
    assert refused == (422, "SOURCE_WORKER_NAMESPACE")
    # A person's own place takes no source, as for `knowledge.source.add`.
    refused = _refusal(namespace="personal-pat", worker_subject=SERVICE)
    assert refused == (422, "PERSONAL_NAMESPACE")
    # So is a namespace claimed at sign-up: the claim's mark starts as a trust's tag
    # does and names no trust.
    registry.homes.add(("agent-quill", claim_codes.CLAIMED_TAG, "agent-quill"))
    refused = _refusal(namespace="agent-quill", worker_subject=SERVICE)
    assert refused == (422, "PERSONAL_NAMESPACE")
    assert registry.written == []

    made = _assign(namespace=SHARED, worker_subject=SERVICE)
    assert (made.created, made.changed) == (True, True)
    (row,) = registry.written
    assert (row.namespace, row.worker_subject, row.access) == (SHARED, SERVICE, "namespace")
    assert (row.owner_subject, row.registrant_subject) == ("", HOST)
    assert domain.is_assigned(row)
    # The service subject cannot assign itself either.
    assert _refusal(SERVICE, namespace=SHARED, worker_subject=SERVICE) == (
        403,
        "SOURCE_WORKER_SELF_ASSIGNED",
    )


def test_a_shared_namespace_takes_a_service_subjects_source_whoever_holds_grants(
    registry: _Registry,
) -> None:
    """Fails when the share rule of an agent's own namespace refuses a shared one, whose
    readers are the audience by design."""
    registry.lent.add((SHARED, SERVICE))
    assert _assign(namespace=SHARED, worker_subject=SERVICE).created is True
    # The subject string does not prove its kind: a person named as worker subject is
    # stored, and no token of that person is ever answered a turn.
    registry.rows.clear()
    assert _assign(namespace=SHARED, worker_subject="pat@example.com").created is True


def test_a_namespace_another_trust_made_is_not_the_subjects_home(registry: _Registry) -> None:
    # The name matches, but the directory row is not the one the agent's trust wrote
    # (inactive, another trust's tag or another owner).
    registry.homes.clear()
    assert _refusal() == (422, "SOURCE_WORKER_NAMESPACE")
    # The directory is read under the lease the row would be written under.
    assert registry.written == [] and registry.leases == [HOME]


# Each passes the wire model's bound on characters and is refused as an item id.
@pytest.mark.parametrize("bad", [" ", "page\n9", "ü" * 1025], ids=["blank", "control", "bytes"])
def test_a_refused_item_id_names_the_items_field(registry: _Registry, bad: str) -> None:
    with pytest.raises(LoomServerError) as refused:
        _assign(items=[{"id": "page-1"}, {"id": bad}])
    assert refused.value.to_detail()["code"] == "BAD_CONFIG"
    # The input has no field `id`: the refusal names the one the caller sent, and the
    # rule, never the id.
    assert refused.value.message == (
        "items: an id is text that is not blank, holds no control character and is "
        "at most 2048 bytes"
    )
    assert registry.written == []


def test_an_unchanged_assignment_writes_no_row(registry: _Registry) -> None:
    first = _assign()
    assert (first.created, first.changed) == (True, True)
    again = _assign()
    assert (again.created, again.changed) == (False, False)
    assert again.source_id == first.source_id
    assert len(registry.written) == 1
    # A change writes one version of the same registration and keeps its creation.
    registry.rows["notes"] = dataclasses.replace(registry.rows["notes"], created_at=_CREATED)
    for change in (
        {"generation": 2},
        {"profile_digest": "cd" * 32},
        {"changed_since": True},
        {"items": [{"id": "page-1"}]},
        {"max_documents": 10},
        {"paused": True},
        {"selection": "listed", "items": [{"id": "space-1"}]},
    ):
        before = len(registry.written)
        changed = _assign(**change)
        assert (changed.created, changed.changed) == (False, True), change
        assert changed.source_id == first.source_id
        assert len(registry.written) == before + 1
        assert registry.written[-1].created_at == _CREATED
        # Each change is applied to the first assignment, so the next one differs too.
        registry.rows["notes"] = registry.written[0]
        registry.rows["notes"] = dataclasses.replace(registry.rows["notes"], created_at=_CREATED)


@pytest.mark.parametrize(
    "change", [{"ref": "notes-2"}, {"reader": "boards"}], ids=["ref", "reader"]
)
def test_a_changed_ref_reader_or_subject_needs_a_remove(
    registry: _Registry, change: dict[str, Any]
) -> None:
    _assign()
    assert _refusal(**change) == (409, "SOURCE_REPLACED")
    assert len(registry.written) == 1


def test_a_changed_worker_subject_needs_a_remove(registry: _Registry) -> None:
    # The row says another subject than the namespace's agent: a build without the
    # column cannot have written it, and no change moves a source to another worker.
    _assign()
    registry.rows["notes"] = dataclasses.replace(
        registry.rows["notes"], worker_subject="sa:fleet:other"
    )
    assert _refusal() == (409, "SOURCE_REPLACED")
    assert len(registry.written) == 1


def test_a_replaced_source_is_assigned_again_under_another_name(registry: _Registry) -> None:
    _assign()
    with pytest.raises(LoomServerError) as refused:
        _assign(ref="notes-2")
    assert refused.value.to_detail()["code"] == "SOURCE_REPLACED"
    assert "under another name" in refused.value.message
    # While the removed source's retirement is queued its name is not free, and the new
    # assignment lands under another one.
    _remove()
    assert _refusal(ref="notes-2") == (409, "SOURCE_RETIRING")
    assert len(registry.written) == 2
    moved = _assign(name="notes-next", ref="notes-2")
    assert (moved.created, moved.changed) == (True, True)
    assert registry.written[-1].name == "notes-next"


@pytest.mark.parametrize("roles", [("admin",), ("admin", "org_admin")], ids=["admin", "org-admin"])
def test_only_the_registrant_changes_an_assignment(
    registry: _Registry, roles: tuple[str, ...]
) -> None:
    _assign()

    async def call() -> Any:
        other = principal(*roles, subject="sa:other-admin", namespaces=(HOME,))
        with acting_as(other):
            return await assigned.handle_knowledge_source_worker_assign(_body(generation=2))

    with pytest.raises(LoomServerError) as refused:
        asyncio.run(call())
    assert refused.value.status_code == 403
    assert refused.value.to_detail()["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
    # The refusal names the subject that assigned the source, which alone changes it.
    assert refused.value.message == (
        f"source 'notes' is managed by {HOST}; only that subject changes it"
    )
    assert len(registry.written) == 1


def _set_paused(paused: bool, caller: Any) -> Any:
    async def call() -> Any:
        with acting_as(caller):
            return await source_ops.handle_knowledge_source_update(
                KnowledgeSourceUpdateInput(org=ORG, namespace=HOME, name="notes", paused=paused)
            )

    return asyncio.run(call())


def test_a_resume_needs_the_role_a_re_sent_assignment_needs(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the subject that assigned a source resumes it with the writer role
    alone: a re-sent assignment with `paused: false` needs admin, and the resume restarts
    a worker subject that writes documents every reader of the namespace reads. Its
    pause, which only stops that worker, stays within the writer role."""

    async def held(org: str, namespace: str, role: Any = None, **_: Any) -> bool:
        # The role the token carries: no grant store is read here.
        auth = current_auth()
        return auth is not None and role in auth.roles

    monkeypatch.setattr(source_ops.authz, "row_in_scope", held)
    _assign()
    lowered = principal("writer", subject=HOST, namespaces=(HOME,))
    assert _set_paused(True, lowered).copies == "none"
    assert decode_assigned_source(registry.rows["notes"])[0].paused is True
    written = len(registry.written)
    with pytest.raises(LoomServerError) as refused:
        _set_paused(False, lowered)
    assert (refused.value.status_code, refused.value.to_detail()["code"]) == (
        403,
        "AUTH_INSUFFICIENT",
    )
    assert len(registry.written) == written
    # Another subject is still answered that the source is managed elsewhere, whatever
    # its role, and the registrant with admin resumes it.
    other = principal("admin", subject="sa:other-admin", namespaces=(HOME,))
    with pytest.raises(LoomServerError) as refused:
        _set_paused(False, other)
    assert refused.value.to_detail()["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
    assert _set_paused(False, principal("admin", subject=HOST, namespaces=(HOME,))).copies == "kept"
    assert decode_assigned_source(registry.rows["notes"])[0].paused is False
    # Resumed, the lowered registrant's own resume is refused all the same: the role is
    # asked of the call, not of what it would change.
    with pytest.raises(LoomServerError) as refused:
        _set_paused(False, lowered)
    assert refused.value.status_code == 403
    assert len(registry.written) == written + 1


def test_the_sealed_decoder_and_the_copy_gate_refuse_an_assigned_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _row()
    assert decode_assigned_source(row)[0].reader == "pages"
    with pytest.raises(WorkerSourceRefused):
        decode_worker_source(row)
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", True)
    assert worker_copied(row) is False
    # Neither does the sync take it as a native or a mirrored source.
    assert not domain.served(row) and not domain.mirror_synced(row)
    # A mirrored assignment decodes, and is no native mirrored source either.
    mirrored = dataclasses.replace(row, access=domain.MIRRORED_ACCESS)
    assert decode_assigned_source(mirrored)[0].reader == "pages"
    assert not domain.served(mirrored) and not domain.mirror_synced(mirrored)
    # And a row that says anything an assignment never holds does not decode as one: an
    # access this build does not know, or a namespace one that carries a bound.
    bound = json.dumps({ASSIGNMENT: _config(permission_lag_bound_s=7200).model_dump_json()})
    with_bound = dataclasses.replace(row.worker_history, config_json=bound)
    assert decode_assigned_source(dataclasses.replace(mirrored, worker_history=with_bound))
    for damaged in (
        dataclasses.replace(row, owner_subject="pat@example.com"),
        dataclasses.replace(row, access="team"),
        dataclasses.replace(row, worker_history=with_bound),
        dataclasses.replace(row, credential_enc="sealed"),
        dataclasses.replace(row, secret_enc="sealed"),
        dataclasses.replace(row, registrant_subject=""),
        dataclasses.replace(row, connection_id="another"),
        dataclasses.replace(row, active=False),
        dataclasses.replace(row, kind="gdrive"),
    ):
        with pytest.raises(AssignedSourceRefused):
            decode_assigned_source(damaged)


def _native_calls() -> list[tuple[str, Any, Any]]:
    at = {"org": ORG, "namespace": HOME, "name": "notes"}
    return [
        (
            "knowledge.source.update",
            source_ops.handle_knowledge_source_update,
            KnowledgeSourceUpdateInput(**at, add_items=[{"type": "page", "id": "a" * 32}]),
        ),
        (
            "knowledge.source.check",
            source_ops.handle_knowledge_source_check,
            KnowledgeSourceCheckInput(**at),
        ),
        (
            "knowledge.source.rotate",
            source_ops.handle_knowledge_source_rotate,
            KnowledgeSourceRotateInput(**at, credential="secret"),
        ),
    ]


def test_every_source_op_but_list_inspect_remove_and_sync_now_refuses_an_assigned_row(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def admin(org: str, namespace: str, role: Any = None, **_: Any) -> bool:
        return True

    async def no_push(src: KnowledgeSource) -> None:
        return None

    monkeypatch.setattr(settings, "knowledge_source_self_service_enabled", True)
    monkeypatch.setattr(source_ops.authz, "row_in_scope", admin)
    monkeypatch.setattr("server.core.request_work.mark_mirrored", lambda: True)
    monkeypatch.setattr("server.knowledge.app.source_push.retire", no_push)
    _assign()
    stored = registry.rows["notes"]

    def code(handler: Any, body: Any) -> str:
        async def call() -> Any:
            with _as(HOST):
                return await handler(body)

        with pytest.raises(LoomServerError) as refused:
            asyncio.run(call())
        return str(refused.value.to_detail()["code"])

    for name, handler, body in _native_calls():
        assert code(handler, body) == "SOURCE_WORKER_OWNED", name
    # The name is taken, for an add and for a sealed registration's name check alike.
    add = KnowledgeSourceAddInput(
        org=ORG,
        namespace=HOME,
        name="notes",
        kind="notion",
        credential="secret",
        items=[{"type": "page", "id": "a" * 32}],
    )
    assert code(source_ops.handle_knowledge_source_add, add) == "SOURCE_EXISTS"
    with pytest.raises(LoomServerError) as taken:
        asyncio.run(source_ops._require_free(ORG, HOME, "notes", owner_subject="pat"))
    assert taken.value.to_detail()["code"] == "SOURCE_EXISTS"
    assert registry.rows["notes"] is stored and len(registry.written) == 1

    async def read() -> tuple[Any, Any]:
        with acting_as(principal("viewer", subject="sa:reader", namespaces=(HOME,))):
            listed = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=HOME)
            )
            return listed.sources[0], await source_ops.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
            )

    # A reader of the namespace is shown the source: it holds no private detail.
    for shown in asyncio.run(read()):
        assert (shown.kind, shown.credential_mode, shown.access) == ("mcp", "worker", "namespace")
        assert shown.items == [{"id": "page-1"}, {"id": "page-2"}]
        assert (shown.worker_subject, shown.reader, shown.managed_by) == (WORKER, "pages", HOST)
        assert shown.owner_subject == "" and shown.owned_by_caller is False
        assert shown.access_rule.reader_policy == domain.POLICY_COLLECTION_WIDE
        # It names its documents, so no later pass brings in another.
        assert shown.access_rule.later_matches is False

    async def remove() -> Any:
        with _as(HOST):
            return await source_ops.handle_knowledge_source_remove(
                KnowledgeSourceRemoveInput(org=ORG, namespace=HOME, name="notes", confirm="notes")
            )

    assert asyncio.run(remove()).documents_pending == 0
    gone = registry.rows["notes"]
    # The retired row keeps its subject and no longer reads as an assignment in force.
    assert gone.active is False and gone.worker_subject == WORKER
    with pytest.raises(AssignedSourceRefused):
        decode_assigned_source(gone)


def test_assignment_waits_for_the_fleet(registry: _Registry) -> None:
    """Fails when an assignment is written beside a process without the `worker_subject`
    column, or when its refusal does not say the rollout holds it back: the reason is how
    a client tells an upgrade from load."""
    registry.fleet_ready = False
    with pytest.raises(LoomServerError) as refused:
        _assign()
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["code"]) == (503, "OVERLOADED")
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert detail["message"] == machines.ROLLOUT_INCOMPLETE
    assert registry.written == []
    assert registry.fleet_asked == [domain.ASSIGNED_SOURCE_MIGRATION]
    # A change waits too: a build without the column would drop the subject.
    registry.fleet_ready = True
    _assign()
    registry.fleet_ready = False
    assert _refusal(generation=2) == (503, "OVERLOADED")
    assert len(registry.written) == 1


def test_a_preview_the_rollout_holds_back_is_answered_retryable(registry: _Registry) -> None:
    """Fails when the preview is declared not idempotent: the error detail then built from
    the rollout gate's 503 is `retryable: false`, as for a call that may have written,
    though the preview writes nothing and the refusal asks for a retry. It builds the
    detail as both transports do (`handler_failure_detail`, then `classified`) and sends
    nothing through either."""
    registry.fleet_ready = False
    op = OPERATIONS_BY_NAME["knowledge.source.worker_assign_preview"]

    async def preview() -> Any:
        body = KnowledgeSourceWorkerAssignPreviewInput(**_body().model_dump())
        with _as(HOST):
            return await assigned.handle_knowledge_source_worker_assign_preview(body)

    with pytest.raises(LoomServerError) as refused:
        asyncio.run(preview())
    status = refused.value.status_code
    body = classified(
        handler_failure_detail(refused.value.to_detail(), status, op.idempotent), status
    )
    assert (status, body["code"], body["retry_after_s"]) == (503, "OVERLOADED", 30)
    assert body["retryable"] is True
    assert registry.written == [] and registry.leases == []


def test_an_assignment_holds_no_more_documents_than_its_own_bound(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a documents bound above MAX_ASSIGNED_DOCUMENTS lets an assignment hold
    more: the assigned source's copy reads grow with the square of its copies."""
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 1_000_000)

    async def preview(**changes: Any) -> Any:
        body = KnowledgeSourceWorkerAssignPreviewInput(**_body(**changes).model_dump())
        with _as(HOST):
            return await assigned.handle_knowledge_source_worker_assign_preview(body)

    above = MAX_ASSIGNED_DOCUMENTS + 1
    assert _refusal(max_documents=above) == (422, "BAD_CONFIG")
    with pytest.raises(LoomServerError) as refused:
        asyncio.run(preview(max_documents=above))
    assert refused.value.to_detail()["code"] == "BAD_CONFIG"
    assert registry.written == []
    _assign(max_documents=MAX_ASSIGNED_DOCUMENTS)
    stored = [decode_assigned_source(row)[0].max_documents for row in registry.written]
    assert stored == [MAX_ASSIGNED_DOCUMENTS]
    # The setting below it holds an assignment to the setting.
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 10)
    assert _refusal(max_documents=11) == (422, "BAD_CONFIG")


def test_the_document_bound_gate_names_its_migration_file() -> None:
    assert (_MIGRATIONS / f"{MAX_DOCUMENTS_MIGRATION:03d}_source_max_documents_gate.sql").exists()


def test_a_row_rewritten_without_the_column_is_not_assigned() -> None:
    row = _row()
    assert domain.is_assigned(row)
    rewritten = dataclasses.replace(row, worker_subject="")
    assert not domain.is_assigned(rewritten)
    with pytest.raises(AssignedSourceRefused):
        decode_assigned_source(rewritten)
    # It stays a worker row, so no native path takes it up either.
    assert domain.is_worker_source(rewritten) and not domain.served(rewritten)
    rule = domain.access_rule(
        rewritten, auth_on=True, mirrors_on=True, team_reads_on=True, copies_on=True
    )
    assert rule.reader_policy == domain.POLICY_NOT_STATED


def test_an_agent_share_is_refused_while_an_assigned_source_is_active(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def create_grant(input: Any, may_replace: Any = None) -> GrantsCreateOutput:
        registry.granted.append(input.subject)
        return GrantsCreateOutput(
            org=input.org,
            namespace=input.namespace,
            subject=input.subject,
            role=input.role,
            granted_at=_CREATED,
        )

    async def unrestricted(org: str, namespace: str) -> bool:
        return False

    async def no_machine(name: str) -> None:
        return None

    async def nothing_granted(org: str, subject: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr(agent_shares, "create_grant", create_grant)
    monkeypatch.setattr("server.auth.authz.may_be_restricted", unrestricted)
    monkeypatch.setattr(agent_shares.machines, "get", no_machine)
    monkeypatch.setattr(agent_shares.agents, "granted", nothing_granted)

    async def share() -> Any:
        with acting_as(principal("admin", subject=WORKER, namespaces=(HOME,))):
            return await agent_shares.handle_grants_share_agent(
                GrantsShareAgentInput(org=ORG, namespace=HOME, grantee="mate", role="viewer")
            )

    _assign()
    with pytest.raises(LoomServerError) as refused:
        asyncio.run(share())
    assert refused.value.status_code == 409
    assert refused.value.to_detail()["code"] == "NAMESPACE_HOLDS_ASSIGNED_SOURCE"
    assert registry.granted == []
    # The check and the grant run under the lease an assignment is written under.
    assert registry.leases.count(HOME) == 2
    # Once the source is removed the same share lands.
    registry.rows["notes"] = dataclasses.replace(registry.rows["notes"], active=False)
    assert asyncio.run(share()).subject == "sa:fleet:mate"
    assert registry.granted == ["sa:fleet:mate"]


def test_an_assigned_source_is_refused_in_a_lent_namespace(registry: _Registry) -> None:
    registry.lent.add((HOME, WORKER))
    assert _refusal() == (409, "SOURCE_WORKER_NAMESPACE_SHARED")
    assert registry.written == []
    # A grant an administrator made is that administrator's decision.
    registry.lent = {(HOME, "sa:some-admin")}
    assert _assign().created is True


@pytest.mark.parametrize(("selection", "later"), [("selected", False), ("listed", True)])
def test_an_assigned_source_states_its_access_rule(
    monkeypatch: pytest.MonkeyPatch, selection: str, later: bool
) -> None:
    items = (AssignedItem(id="space-1"),)
    row = encode_assigned_source(
        org=ORG,
        namespace=HOME,
        name="notes",
        source_id="11111111-2222-4333-8444-555555555555",
        worker_subject=WORKER,
        registrant=HOST,
        access=NAMESPACE_ACCESS,
        config=_config(selection=selection),
        items=items,
    )
    # No switch changes it: sign-in, mirrored sources, worker team reads, worker copies.
    for auth_on, mirrors_on, team_reads_on, copies_on in itertools.product((True, False), repeat=4):
        rule = domain.access_rule(
            row,
            auth_on=auth_on,
            mirrors_on=mirrors_on,
            team_reads_on=team_reads_on,
            copies_on=copies_on,
        )
        assert rule == domain.AccessRule(domain.POLICY_COLLECTION_WIDE, stores_copy=True)
    # As list and inspect answer it: the rule follows the registration they decoded.
    shown, decoded = source_ops._assignment(row, {})
    assert shown["items"] == [{"id": "space-1"}] and decoded is not None
    assert decoded.selection == selection
    answered = source_ops._access_rule(row, items_shown=bool(shown), assignment=decoded)
    assert answered.reader_policy == "collection_wide" and answered.stores_copy is True
    assert answered.later_matches is later and answered.limits == []
    # A worker row that is not assigned states no rule.
    sealed = dataclasses.replace(
        row, access=domain.MIRRORED_ACCESS, owner_subject="pat@example.com", worker_subject=""
    )
    for unassigned in (sealed, dataclasses.replace(row, worker_subject="")):
        assert source_ops._assignment(unassigned, {}) == ({}, None)
        answered = source_ops._access_rule(unassigned, items_shown=True)
        assert answered.reader_policy == "not_stated"
        assert answered.stores_copy is None and answered.later_matches is None


def test_the_assignment_gate_names_its_migration_file() -> None:
    added = [
        path.name
        for path in _MIGRATIONS.glob("*.sql")
        if "worker_subject" in path.read_text(encoding="utf-8")
        and "loom.knowledge_sources" in path.read_text(encoding="utf-8")
    ]
    assert added == [f"{domain.ASSIGNED_SOURCE_MIGRATION:03d}_knowledge_source_worker_subject.sql"]


# --- removal: the copies are retired by the source's id, never by its name ------------


def test_removing_an_assigned_source_queues_its_retirement(registry: _Registry) -> None:
    source_id = _assign().source_id
    registry.put(source_id, "page-1", "page-2")
    out = _remove()
    # Filed under the namespace itself, never a mirror, and before the row went inactive
    # (the queue of this fixture refuses an entry for an inactive row).
    [entry] = registry.queue.values()
    assert (entry.source_id, entry.namespace, entry.home) == (source_id, HOME, HOME)
    assert entry.assigned and not is_mirror_name(entry.home) and entry.reason == "removed"
    assert datetime.fromisoformat(entry.queued_at).tzinfo is not None
    gone = registry.rows["notes"]
    assert gone.active is False and gone.pending_delete is True
    # The call retired the copies itself: one page, one audit row, none left.
    assert out.documents_pending == 0 and registry.documents == {}
    [page] = registry.pages
    assert page == sorted(assigned_uri(source_id, d) for d in ("page-1", "page-2"))
    # The row names who asked: the caller here, the sync worker in a pass.
    [row] = registry.audited
    assert row["event"] == "knowledge.delete" and row["actor"].endswith(f":{HOST}")
    assert row["subject"].pop("pass_id").startswith("p_")
    assert row["subject"] == {
        "source_id": source_id,
        "source_name": "notes",
        "documents": 2,
        "reason": "removed",
        "mechanism": "source_removed",
        "profile_digest": DIGEST,
        "address_sha256s": [address_sha256(uri) for uri in page],
    }


def test_a_removal_beside_a_held_turn_lease_leaves_the_copies_to_the_worker(
    registry: _Registry,
) -> None:
    source_id = _assign().source_id
    registry.put(source_id, "page-1", "page-2")
    registry.turn_busy = True
    # A sync turn, or the worker already retiring, holds the source: no error, and the
    # answer says what is still live.
    assert _remove().documents_pending == 2
    assert registry.pages == [] and len(registry.documents) == 2
    assert source_id in registry.queue and registry.rows["notes"].active is False


@pytest.mark.parametrize("failing", ["lease", "page"])
def test_a_removal_whose_retirement_fails_answers_what_is_still_live(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    source_id = _assign().source_id
    registry.put(source_id, "page-1", "page-2")

    @contextlib.asynccontextmanager
    async def no_lease(name: str, **_: Any) -> AsyncIterator[None]:
        raise cleanup.leases.LeaseUnavailable("the lease store did not answer")
        yield

    async def no_page(input: Any, **_: Any) -> None:
        raise RuntimeError("the statement failed")

    if failing == "lease":
        monkeypatch.setattr(cleanup.leases, "cluster_lease", no_lease)
    else:
        monkeypatch.setattr(cleanup.writes, "handle_knowledge_bulk_delete", no_page)
    # The row is inactive and the entry queued before the request retires anything, so
    # the removal stands: the answer is the count, and the worker retires the rest.
    assert _remove().documents_pending == 2
    assert source_id in registry.queue and registry.rows["notes"].active is False
    # A second call finds no active source, as after any removal.
    with pytest.raises(LoomServerError) as gone:
        _remove()
    assert gone.value.to_detail()["code"] == "SOURCE_NOT_FOUND"


def test_a_removal_that_retires_copies_is_priced_as_its_own_shape(registry: _Registry) -> None:
    op = OPERATIONS_BY_NAME["knowledge.source.remove"]
    # The request retires for REQUEST_SECONDS before it answers; no other removal does.
    assert op.shape_budgets_p99_ms["assigned"] >= cleanup.REQUEST_SECONDS * 1000 + op.budget_p99_ms
    _assign()

    async def served() -> str:
        note_budget_shape("")
        with _as(HOST):
            await source_ops.handle_knowledge_source_remove(
                KnowledgeSourceRemoveInput(org=ORG, namespace=HOME, name="notes", confirm="notes")
            )
        return current_budget_shape()

    assert asyncio.run(served()) == "assigned"


@pytest.mark.parametrize(
    "caller",
    [
        principal("admin", subject="sa:other-admin", namespaces=(HOME,)),
        principal("admin", "org_admin", subject="sa:org-admin", namespaces=(HOME,)),
        principal("admin", subject=WORKER, namespaces=(HOME,)),
        # A platform admin's role on a token another subject acts through is not its own.
        principal(
            "platform_admin", subject="sa:operator", namespaces=(), impersonated_by="sa:gateway"
        ),
    ],
    ids=["namespace-admin", "org-admin", "worker-subject", "delegated-platform-admin"],
)
def test_only_the_registrant_or_an_operator_removes_an_assigned_source(
    registry: _Registry, caller: Any
) -> None:
    source_id = _assign().source_id
    registry.put(source_id, "page-1")
    with pytest.raises(LoomServerError) as refused:
        _remove(caller)
    assert refused.value.status_code == 403
    assert refused.value.to_detail()["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
    # The refusal names the subject that assigned the source and who else removes it.
    assert refused.value.message.startswith(
        f"source 'notes' is managed by {HOST}; only that subject or a platform "
        "administrator removes it"
    )
    # Nothing was written: the row is active, nothing is queued and the copy is live.
    assert registry.rows["notes"].active and len(registry.written) == 1
    assert registry.queue == {} and len(registry.documents) == 1
    # The deployment's operator removes it, as the subject that assigned it does.
    operator = principal("platform_admin", subject="sa:operator", namespaces=())
    assert _remove(operator).documents_pending == 0
    assert registry.rows["notes"].active is False and source_id in registry.queue


@pytest.mark.parametrize("sign_in", [True, False], ids=["sign-in-on", "sign-in-off"])
def test_a_removal_with_no_principal_passes_only_where_sign_in_is_off(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch, sign_in: bool
) -> None:
    _assign()
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: sign_in)

    async def call() -> Any:
        with acting_as(None):
            return await source_ops.handle_knowledge_source_remove(
                KnowledgeSourceRemoveInput(org=ORG, namespace=HOME, name="notes", confirm="notes")
            )

    if sign_in:
        with pytest.raises(LoomServerError) as refused:
            asyncio.run(call())
        assert refused.value.to_detail()["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
        assert registry.rows["notes"].active and registry.queue == {}
    else:
        assert asyncio.run(call()).documents_pending == 0
        assert registry.rows["notes"].active is False


def test_a_name_is_refused_while_its_retirement_is_pending(registry: _Registry) -> None:
    first = _assign().source_id
    _remove()
    assert _refusal() == (409, "SOURCE_RETIRING")
    assert len(registry.written) == 2  # the assignment and its removal, nothing since
    # Once the entry is cleared the name is free, and the new source is another
    # registration: it owns nothing the first one wrote.
    registry.queue.clear()
    again = _assign()
    assert again.created is True and again.source_id != first
    assert registry.rows["notes"].active and registry.rows["notes"].source_id == again.source_id


def test_a_source_added_again_under_a_name_owns_no_old_copy(registry: _Registry) -> None:
    first = _assign().source_id
    registry.put(first, "page-1", "page-2")
    assert _remove().documents_pending == 0
    registry.queue.clear()
    second = _assign().source_id
    # Both sources' copies carry the name's tag; one of the first lands late.
    registry.put(second, "page-1")
    registry.put(first, "page-3")
    assert asyncio.run(registry.count_documents(ORG, HOME, "source:notes")) == 2
    late = retirement_queue.Retirement(ORG, HOME, "notes", first, "mcp", HOME)
    assert asyncio.run(cleanup.retire_copies(late, lambda: False, REMOVED_BY)) is True
    # Retiring the first source took its own copy and left the second's.
    assert registry.pages[-1] == [assigned_uri(first, "page-3")]
    assert list(registry.documents) == [assigned_uri(second, "page-1")]
    # And the second source's removal counts and retires only what it owns.
    registry.put(first, "page-4")
    assert _remove().documents_pending == 0
    assert registry.pages[-1] == [assigned_uri(second, "page-1")]
    assert list(registry.documents) == [assigned_uri(first, "page-4")]


def test_deactivating_a_namespace_queues_its_assigned_sources(registry: _Registry) -> None:
    source_id = _assign().source_id
    assert asyncio.run(source_ops.deactivate_namespace_sources(ORG, HOME)) == ["notes"]
    entry = registry.queue[source_id]
    assert (entry.home, entry.reason, entry.assigned) == (HOME, "removed", True)
    gone = registry.rows["notes"]
    assert gone.active is False and gone.pending_delete is True
    assert gone.worker_subject == WORKER


def test_an_address_names_its_source_and_hashes_the_documents_id() -> None:
    source_id = "11111111-2222-4333-8444-555555555555"
    uri = assigned_uri(source_id, "page/1 ü")
    assert uri == f"source-doc:{source_id}:" + hashlib.sha256("page/1 ü".encode()).hexdigest()
    assert uri.startswith(assigned_prefix(source_id))
    # One source's range holds no other source's address, a look-alike id included.
    assert not assigned_uri(source_id + "0", "page/1 ü").startswith(assigned_prefix(source_id))


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")
def test_a_members_own_document_at_a_look_alike_address_is_not_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = KeptCH(tmp_path, ddl("documents"))
    mine, other = "11111111-2222-4333-8444-555555555555", "99999999-2222-4333-8444-555555555555"
    copies = sorted(assigned_uri(mine, f"page-{n}") for n in range(3))
    rows = [(HOME, uri, domain.SYNC_WORKER_ACTOR, False) for uri in copies]
    rows += [
        # A member's document at an address of the source's form, another source's copy,
        # a copy already retired, and the same address in another namespace.
        (HOME, assigned_uri(mine, "members-own"), "user:pat@example.com", False),
        (HOME, assigned_uri(other, "page-0"), domain.SYNC_WORKER_ACTOR, False),
        (HOME, assigned_uri(mine, "retired"), domain.SYNC_WORKER_ACTOR, True),
        ("fleet-other", assigned_uri(mine, "page-0"), domain.SYNC_WORKER_ACTOR, False),
    ]
    for namespace, uri, actor, superseded in rows:
        asyncio.run(
            ch.execute(
                "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, "
                "version, actor, superseded_at) SELECT {org:String}, {ns:String}, "
                "{uri:String}, 'text', ['source:notes'], 1, {actor:String}, "
                "if({gone:Bool}, now(), NULL)",
                {"org": ORG, "ns": namespace, "uri": uri, "actor": actor, "gone": superseded},
            )
        )
    assert asyncio.run(source_store.assigned_copies(ORG, HOME, mine, "", 500, ch=ch)) == copies
    assert asyncio.run(source_store.assigned_copies(ORG, HOME, mine, copies[0], 1, ch=ch)) == [
        copies[1]
    ]
    assert asyncio.run(source_store.count_assigned_copies(ORG, HOME, mine, ch=ch)) == 3
    # The grouped count answers each source the same number, and no row for a source
    # that holds no live copy of the worker's.
    empty = "55555555-2222-4333-8444-555555555555"
    counted = source_store.count_copies_by_source(ORG, HOME, [other, empty, mine], ch=ch)
    assert asyncio.run(counted) == {mine: 3, other: 1}
    assert asyncio.run(source_store.count_copies_by_source(ORG, HOME, [mine], ch=ch)) == {mine: 3}

    # The retirement tombstones exactly what that read answers.
    pages: list[list[str]] = []

    async def bulk_delete(input: Any, **_: Any) -> None:
        pages.append(list(input.source_uris))

    async def audit_emit(event: str, **row: Any) -> str:
        return ""

    monkeypatch.setattr(source_store, "_default_client", lambda: ch)
    monkeypatch.setattr(cleanup.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(cleanup.audit, "emit", audit_emit)
    entry = retirement_queue.Retirement(ORG, HOME, "notes", mine, "mcp", HOME)
    assert asyncio.run(cleanup.retire_copies(entry, lambda: False, REMOVED_BY)) is True
    assert pages == [copies]


def _preview(**changes: Any) -> Any:
    async def call() -> Any:
        body = KnowledgeSourceWorkerAssignPreviewInput(**_body(**changes).model_dump())
        with _as(HOST):
            return await assigned.handle_knowledge_source_worker_assign_preview(body)

    return asyncio.run(call())


def test_a_mirrored_assignment_waits_for_every_process_to_store_lists(
    registry: _Registry,
) -> None:
    """Fails when a mirrored assignment, or its preview, is written while a process that
    reads a copy's list as unread may run, a namespace one is held back by it, or a held
    namespace source is switched to `access: mirrored` meanwhile."""
    registry.fleet_behind = {domain.ACCESS_LISTS_MIGRATION}
    for call in (_assign, _preview):
        with pytest.raises(LoomServerError) as refused:
            call(access="mirrored")
        detail = refused.value.to_detail()
        assert (refused.value.status_code, detail["code"]) == (503, "OVERLOADED")
        assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert registry.written == []
    assert _assign().created is True
    assert registry.rows["notes"].access == domain.NAMESPACE_ACCESS
    written = len(registry.written)
    for call in (_assign, _preview):
        with pytest.raises(LoomServerError) as refused:
            call(access="mirrored")
        assert (refused.value.status_code, refused.value.to_detail()["code"]) == (503, "OVERLOADED")
    assert len(registry.written) == written
    assert registry.queue == {}


def test_a_mirrored_assignment_names_the_rollout_beside_a_process_without_the_subject_column(
    registry: _Registry,
) -> None:
    """Fails when a mirrored assignment, or its preview, held back by the gate that
    answers first beside a process older than the `worker_subject` column does not name
    `rollout_incomplete`, the reason a mirrored assignment gives until every process
    stores access lists."""
    registry.fleet_ready = False
    for call in (_assign, _preview):
        with pytest.raises(LoomServerError) as refused:
            call(access="mirrored")
        detail = refused.value.to_detail()
        assert (refused.value.status_code, detail["code"]) == (503, "OVERLOADED")
        assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert registry.written == []
    assert registry.fleet_asked == [domain.ASSIGNED_SOURCE_MIGRATION] * 2


@pytest.mark.parametrize(
    "change",
    [
        {"paused": True},
        {"paused": False},
        {"discover_org_wide": True},
        {"discover_org_wide": False},
    ],
    ids=["pause", "resume", "discovery-on", "discovery-off"],
)
def test_a_change_of_an_assigned_source_names_the_rollout_beside_a_process_without_the_column(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch, change: dict[str, bool]
) -> None:
    """Fails when `knowledge.source.update` pauses or resumes an assigned source, or sets
    its `discover_org_wide`, beside a process without the `worker_subject` column, or
    when its refusal does not name `rollout_incomplete`."""

    async def held(org: str, namespace: str, role: Any = None, **_: Any) -> bool:
        # The role the token carries: no grant store is read here.
        auth = current_auth()
        return auth is not None and role in auth.roles

    async def update() -> Any:
        with _as(HOST):
            return await source_ops.handle_knowledge_source_update(
                KnowledgeSourceUpdateInput(org=ORG, namespace=HOME, name="notes", **change)
            )

    monkeypatch.setattr(source_ops.authz, "row_in_scope", held)
    _assign()
    # Every other gate of the call passes, so the refusal is this gate's.
    registry.fleet_behind = {domain.ASSIGNED_SOURCE_MIGRATION}
    with pytest.raises(LoomServerError) as refused:
        asyncio.run(update())
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["code"]) == (503, "OVERLOADED")
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert detail["message"] == machines.ROLLOUT_INCOMPLETE
    assert registry.fleet_asked[-1] == domain.ASSIGNED_SOURCE_MIGRATION
    assert len(registry.written) == 1


def test_a_mirrored_assignment_stores_its_access_and_bound(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the access or the bound is not stored, the preview does not word the
    rule or the limits, or a bound outside the deployment's limits is taken."""
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    monkeypatch.setattr(settings, "knowledge_source_permission_lag_max_seconds", 86_400)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 604_800)
    preview = _preview(access="mirrored")
    assert preview.access_rule.reader_policy == domain.POLICY_SOURCE_PERMISSION_CHECKED
    rule = preview.access_rule
    assert (rule.permission_lag_bound_s, rule.capped) == (86_400, False)
    assert (
        preview.permission_lag_bound_min_s,
        preview.permission_lag_bound_max_s,
        preview.permission_lag_bound_default_s,
    ) == (1800, 86_400, 86_400)
    assert _preview().permission_lag_bound_max_s == 0
    for bound, words in ((1799, "at least 1800 s"), (86_401, "at most 86400 s")):
        with pytest.raises(LoomServerError) as refused:
            _assign(access="mirrored", permission_lag_bound_s=bound)
        assert refused.value.to_detail()["code"] == "BAD_CONFIG"
        assert words in refused.value.to_detail()["message"]
    with pytest.raises(LoomServerError) as refused:
        _assign(permission_lag_bound_s=7200)
    assert "only a mirrored source has one" in refused.value.to_detail()["message"]
    with pytest.raises(LoomServerError) as refused:
        _assign(access="mirrored", selection="listed", items=[{"id": "c"}], changed_since=True)
    assert refused.value.to_detail()["message"].startswith("changed_since:")
    assert registry.written == []
    assert _assign(access="mirrored", permission_lag_bound_s=7200).created is True
    row = registry.rows["notes"]
    assert row.access == domain.MIRRORED_ACCESS
    assert decode_assigned_source(row)[0].permission_lag_bound_s == 7200
    audited = assigned.worker_assign_audit_subject(
        _body(access="mirrored", permission_lag_bound_s=7200),
        {"name": "notes", "source_id": row.source_id, "created": True, "changed": True},
    )
    assert (audited["access"], audited["permission_lag_bound_s"]) == ("mirrored", 7200)


def test_a_call_without_access_keeps_the_held_access_and_bound(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an item change, a pause or a re-send without `access` switches a
    mirrored source back to its namespace or resets its bound, or when an explicit
    other access widens it without the hash of its preview."""

    async def no_mirror(org: str, namespace: str) -> str:
        return ""  # nothing uploaded yet: the namespace has no mirror

    monkeypatch.setattr(mirrors, "live_mirror", no_mirror)
    _assign(access="mirrored", permission_lag_bound_s=7200)
    held = registry.rows["notes"]
    assert _assign(items=[{"id": "page-3"}]).changed is True
    row = registry.rows["notes"]
    assert row.access == domain.MIRRORED_ACCESS
    assert decode_assigned_source(row)[0].permission_lag_bound_s == 7200
    assert decode_assigned_source(row)[1] == (AssignedItem(id="page-3"),)
    written = len(registry.written)
    assert _assign(items=[{"id": "page-3"}]).changed is False
    assert len(registry.written) == written
    with pytest.raises(LoomServerError) as refused:
        _assign(access="namespace", items=[{"id": "page-3"}])
    assert refused.value.to_detail()["code"] == "PRECONDITION_FAILED"
    assert refused.value.to_detail()["reason"] == "preview_required"
    assert registry.rows["notes"].access == domain.MIRRORED_ACCESS
    # `access=mirrored` without a bound resets it to the default.
    assert _assign(access="mirrored", items=[{"id": "page-3"}]).changed is True
    assert decode_assigned_source(registry.rows["notes"])[0].permission_lag_bound_s is None
    # A pause re-encodes the held row with its own access.
    _set_paused(True, principal("admin", subject=HOST, namespaces=(HOME,)))
    assert registry.rows["notes"].access == domain.MIRRORED_ACCESS
    assert held.source_id == registry.rows["notes"].source_id
