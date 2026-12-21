"""knowledge.source.list and knowledge.source.inspect on a source worker's registration:
how it reads is shown to every reader of the namespace, the worker and profile it runs
on to its owner and a namespace administrator, and the owner's account to its owner
alone."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from server.auth import authz
from server.core import request_work
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceWorker,
)
from server.knowledge.app import connected_accounts
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.mcp_identity import ResourceIdentity
from server.knowledge.domain.mcp_worker_source import WorkerSourceConfig, encode_worker_source
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import source_access as source_access_store
from server.operations.base import Role
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "team"
OWNER = "owner@example.com"
WORKER_ID = UUID("0b0b0b0b-1111-4222-8333-444444444444")
CONNECTION = UUID("0c0c0c0c-1111-4222-8333-444444444444")
DIGEST = "ab" * 32
# Past 2**53, so a JSON number would round it.
GENERATION = 2**60 + 1


@pytest.fixture(autouse=True)
def _no_card_retirements_or_access_count_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    # The card read asks the admin grant, the retirements read asks it or, for a mirrored
    # source, the platform admin role, and an assigned source's access counts ask it,
    # tested in test_catalog_admin.py, test_connected_source_operations.py,
    # test_knowledge_sources.py and test_source_access_counts.py, so the grants these
    # tests count are the worker entry's.
    monkeypatch.setattr(source_ops.catalog_admin, "cards_of", AsyncMock(return_value={}))
    monkeypatch.setattr(source_ops, "_fill_retirements", AsyncMock())
    monkeypatch.setattr(source_ops, "_fill_access_counts", AsyncMock())


def _registration(name: str = "wiki", serial: int = 1, **changes: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "version": 1,
        "worker_id": WORKER_ID,
        "profile_digest": DIGEST,
        "approval_generation": 7,
        "owner_connection_id": CONNECTION,
        "owner_connection_generation": GENERATION,
        "selection_generation": 2,
        "mode": "selected_refresh",
        "reader_policy": "owner_only",
        "interval_seconds": 900,
    }
    return encode_worker_source(
        org=ORG,
        namespace=NS,
        name=name,
        source_id=UUID(int=serial),
        owner=OWNER,
        config=WorkerSourceConfig(**{**fields, **changes}),
        selection=(
            ResourceIdentity(type="resource", id="urn:page:1"),
            ResourceIdentity(type="resource", id="urn:page:2"),
        ),
    )


def _assigned() -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader="pages",
        ref="notes-1",
        generation=1,
        profile_digest=DIGEST,
        selection="selected",
        changed_since=False,
        max_documents=2000,
        paused=False,
    )
    return encode_assigned_source(
        org=ORG,
        namespace=NS,
        name="notes",
        source_id="22222222-2222-4333-8444-555555555555",
        worker_subject="sa:fleet:scout",
        registrant="sa:host-control",
        access=NAMESPACE_ACCESS,
        config=config,
        items=(AssignedItem(id="page-1"),),
    )


class _Store:
    def __init__(self, rows: list[KnowledgeSource], states: dict[str, dict] | None = None) -> None:
        self.rows = {row.name: row for row in rows}
        # Each source's namespace sync state `detail`, by name.
        self.states = states or {}

    async def list_sources(self, org: str, namespace: str) -> list[KnowledgeSource]:
        return sorted(self.rows.values(), key=lambda row: row.name)

    async def get_source(self, org: str, namespace: str, name: str) -> KnowledgeSource | None:
        return self.rows.get(name)

    async def read_states(self, org: str, namespace: str, names: list[str]) -> dict[str, Any]:
        return {
            name: {"detail": json.dumps(self.states[name])} for name in names if name in self.states
        }

    async def directory_row(self, org: str, namespace: str) -> Any:
        from server.knowledge.store.sources import DirectoryRow

        return DirectoryRow(inactive=False, claimed_at_signup=False)

    async def source_documents(self, org: str, namespace: str, tag: str) -> list[dict[str, Any]]:
        return []


@dataclasses.dataclass
class _Caller:
    """The grants and canonical subject the auth reads answer, and every read made."""

    admin: bool = False
    writer: bool = True
    # The canonical subject own_subject answers, or the error it raises.
    subject: str | Exception = "reader@example.com"
    grant_error: Exception | None = None
    grants: list[tuple[Role, bool]] = dataclasses.field(default_factory=list)
    own: AsyncMock = dataclasses.field(default_factory=AsyncMock)


@dataclasses.dataclass
class _Seen:
    listed: Any
    inspected: Any
    # Whether the list's and the inspect's request was marked as serving a mirror.
    list_marked: bool
    inspect_marked: bool


def _no_rates(monkeypatch: pytest.MonkeyPatch) -> None:
    """The budget reads, which ask the admin grant and are tested in
    test_source_rate_views.py: none here, so `grants` counts the worker entry's alone."""
    monkeypatch.setattr(source_ops, "_list_rates", AsyncMock(return_value={}))
    monkeypatch.setattr(source_ops, "_fill_rate", AsyncMock())


def _seen(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[KnowledgeSource],
    caller: _Caller,
    mirrors: list[dict[str, Any]] | None = None,
    states: dict[str, dict] | None = None,
) -> list[_Seen]:
    """Each row as list and inspect answer it to `caller`, each call in its own request.
    The inspect's mirror plan finds `mirrors` as the namespace's active mirrored sources;
    with none, only the worker entry can mark a request. `states` is each source's
    namespace sync state by name."""
    monkeypatch.setattr(source_ops, "store", _Store(rows, states))

    async def active_sources(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return list(mirrors or [])

    monkeypatch.setattr(source_access_store, "active_sources", active_sources)

    async def row_in_scope(
        _org: str, _namespace: str, role: Role = Role.VIEWER, *, hides_answer: bool = True
    ) -> bool:
        caller.grants.append((role, hides_answer))
        if caller.grant_error is not None:
            raise caller.grant_error
        return caller.admin if role == Role.ADMIN else caller.writer

    if isinstance(caller.subject, Exception):
        caller.own.side_effect = caller.subject
    else:
        caller.own.return_value = (ORG, caller.subject)
    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(connected_accounts, "own_subject", caller.own)
    _no_rates(monkeypatch)
    subject = caller.subject if isinstance(caller.subject, str) else "anon"

    async def read() -> list[_Seen]:
        with acting_as(principal("viewer", subject=subject, namespaces=(NS,))):
            listing = request_work.begin()
            listed = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=NS)
            )
            seen = []
            for entry in listed.sources:
                inspecting = request_work.begin()
                inspected = await source_ops.handle_knowledge_source_inspect(
                    KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=entry.name)
                )
                seen.append(
                    _Seen(entry, inspected, listing.mirror_marked, inspecting.mirror_marked)
                )
            return seen

    return asyncio.run(read())


_PUBLIC = KnowledgeSourceWorker(mode="selected_refresh", interval_seconds=900, resource_count=2)
# An operator also reads the turn's state; no turn has run, so each field is empty.
_OPERATOR = _PUBLIC.model_copy(
    update={
        "worker_id": WORKER_ID,
        "profile_digest": DIGEST,
        "status": "",
        "last_synced_at": "",
        "requested_at": "",
        "hinted_at": "",
    }
)
# The owner alone reads the account and what a replacement of the selection sends: the
# registration's id and its team access.
_OWNER = _OPERATOR.model_copy(
    update={
        "connection_id": CONNECTION,
        "connection_generation": str(GENERATION),
        "source_id": UUID(int=1),
        "team_access": False,
    }
)
_OUTAGE = BackendUnavailableError("grant store unavailable", operation="grants")


@pytest.mark.parametrize(
    ("caller", "expected"),
    [
        (_Caller(subject=OWNER), _OWNER),
        (_Caller(admin=True, subject=OWNER), _OWNER),
        (_Caller(admin=True, subject="admin@example.com"), _OPERATOR),
        (_Caller(), _PUBLIC),
        (
            _Caller(subject=AuthInsufficientError("a personal signed-in identity is required")),
            _PUBLIC,
        ),
        (_Caller(subject=OWNER, writer=False), _PUBLIC),
        (_Caller(admin=True, subject=OWNER, writer=False), _OPERATOR),
        (_Caller(subject=OWNER, grant_error=_OUTAGE), _PUBLIC),
        (_Caller(admin=True, subject=_OUTAGE), _OPERATOR),
        (_Caller(subject=_OUTAGE), _PUBLIC),
    ],
    ids=[
        "owner",
        "owner-and-admin",
        "namespace-admin",
        "other-reader",
        "no-personal-identity",
        "owner-without-writer",
        "owner-without-writer-but-admin",
        "grant-read-fails",
        "admin-whose-subject-read-fails",
        "reader-whose-subject-read-fails",
    ],
)
def test_a_registration_shows_its_binding_to_its_operators_and_its_account_to_its_owner(
    monkeypatch: pytest.MonkeyPatch, caller: _Caller, expected: KnowledgeSourceWorker
) -> None:
    caller = dataclasses.replace(caller, grants=[], own=AsyncMock())
    [seen] = _seen(monkeypatch, [_registration()], caller)
    assert seen.listed.worker == expected
    # Inspect answers the selected resource ids to the owner alone; the list never does.
    selected = {"resources": ["urn:page:1", "urn:page:2"]} if expected == _OWNER else {}
    assert seen.inspected.worker == expected.model_copy(update=selected)
    for shown in (seen.listed, seen.inspected):
        assert shown.owned_by_caller is (expected == _OWNER) and shown.paused is False
        # The registration still shows no upstream identifier, credential or owner.
        assert shown.items == [] and shown.config == {} and shown.owner_subject == ""
    # Only an answer that carries the binding serves private detail.
    private = expected != _PUBLIC
    assert (seen.list_marked, seen.inspect_marked) == (private, private)
    dumped = seen.listed.model_dump_json()
    assert "urn:page" not in dumped and "approval" not in dumped
    # The grant reads decide only what the listing shows.
    assert all(hides is False for _, hides in caller.grants)


_HINTED = "2026-01-01T00:05:00+00:00"


@pytest.mark.parametrize(
    ("caller", "shown"),
    [
        (_Caller(subject=OWNER), _HINTED),
        (_Caller(admin=True, subject="admin@example.com"), _HINTED),
        (_Caller(), None),
        (_Caller(subject="writer@example.com"), None),
        (_Caller(subject=OWNER, writer=False), None),
    ],
    ids=["owner", "namespace-admin", "reader", "another-writer", "owner-without-writer"],
)
def test_the_time_of_an_early_refresh_is_answered_to_the_registrations_operators_alone(
    monkeypatch: pytest.MonkeyPatch, caller: _Caller, shown: str | None
) -> None:
    """Fails when list or inspect answers `hinted_at` to a caller who is neither the
    registration's owner with the writer role nor a namespace administrator, when it
    reaches the `sync` block every reader of the namespace is shown, or when a stored
    value that is not a string is answered as it is."""
    caller = dataclasses.replace(caller, grants=[], own=AsyncMock())
    state = {"status": "ok", "last_synced_at": "2026-01-01T00:10:00+00:00", "hinted_at": _HINTED}
    [seen] = _seen(monkeypatch, [_registration()], caller, states={"wiki": state})
    for answer in (seen.listed, seen.inspected):
        assert answer.worker.hinted_at == shown
        assert answer.worker.status == (None if shown is None else "ok")
        assert "hinted_at" not in answer.sync.model_dump()
        assert _HINTED not in answer.sync.model_dump_json()
    if shown is not None:
        [again] = _seen(monkeypatch, [_registration()], caller, states={"wiki": {"hinted_at": 7}})
        assert (again.listed.worker.hinted_at, again.inspected.worker.hinted_at) == ("", "")


@pytest.mark.parametrize(
    ("caller", "grants"),
    [(_Caller(), [Role.ADMIN]), (_Caller(subject=OWNER), [Role.WRITER])],
    ids=["reader", "owner"],
)
def test_a_listing_reads_the_callers_standing_once_for_every_registration(
    monkeypatch: pytest.MonkeyPatch, caller: _Caller, grants: list[Role]
) -> None:
    caller = dataclasses.replace(caller, grants=[], own=AsyncMock())
    rows = [_registration(f"wiki-{n}", serial=n) for n in (1, 2, 3)]
    monkeypatch.setattr(source_ops, "store", _Store(rows))
    monkeypatch.setattr(connected_accounts, "own_subject", caller.own)
    caller.own.return_value = (ORG, caller.subject)

    async def row_in_scope(_org: str, _namespace: str, role: Role, **_: Any) -> bool:
        caller.grants.append((role, False))
        return role == Role.WRITER

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    _no_rates(monkeypatch)

    async def listed() -> list[Any]:
        with acting_as(principal("viewer", subject=str(caller.subject), namespaces=(NS,))):
            request_work.begin()
            out = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=NS)
            )
            return out.sources

    entries = asyncio.run(listed())
    assert len(entries) == 3 and all(entry.worker is not None for entry in entries)
    assert [role for role, _ in caller.grants] == grants
    assert caller.own.await_count == 1


def test_a_readers_inspect_beside_an_active_mirror_shows_only_the_public_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _registration(mode="snapshot", interval_seconds=None)
    active = {
        "namespace": NS,
        "name": row.name,
        "credential_mode": row.credential_mode,
        "source_id": row.source_id,
        "owner_subject": OWNER,
    }
    [seen] = _seen(monkeypatch, [row], _Caller(), mirrors=[active])
    public = KnowledgeSourceWorker(mode="snapshot", interval_seconds=None, resource_count=2)
    assert seen.listed.worker == public and seen.inspected.worker == public
    # The inspect's mirror plan marks its request on its own; the listing stays unmarked.
    assert seen.inspect_marked and not seen.list_marked


def test_a_live_owner_only_registration_has_no_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    row = _registration(mode="live", reader_policy="owner_only", interval_seconds=None)
    [seen] = _seen(monkeypatch, [row], _Caller())
    assert seen.listed.worker == KnowledgeSourceWorker(
        mode="live", interval_seconds=None, resource_count=2
    )


def test_any_other_source_has_no_worker_entry_and_asks_no_standing_for_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="decks",
        kind="gdrive",
        source_id="33333333-2222-4333-8444-555555555555",
        items=[{"type": "folder", "id": "f1"}],
    )
    caller = _Caller(admin=True, subject=OWNER)
    seen = _seen(monkeypatch, [native, _assigned()], caller)
    assert caller.grants == [] and caller.own.await_count == 0
    for each in seen:
        assert each.listed.worker is None and each.inspected.worker is None
        assert not each.list_marked and not each.inspect_marked
    # An assigned source keeps what it showed before.
    notes = next(each for each in seen if each.listed.name == "notes")
    for shown in (notes.listed, notes.inspected):
        assert shown.items == [{"id": "page-1"}]
        assert (shown.worker_subject, shown.reader, shown.managed_by) == (
            "sa:fleet:scout",
            "pages",
            "sa:host-control",
        )
