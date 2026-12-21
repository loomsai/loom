"""Stopped mirrored sources queue deletion independently of their replaceable names."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from server.core import diagnostics
from server.core.errors import ValidationError
from server.knowledge.api.models_sources import KnowledgeSourceRemoveInput
from server.knowledge.app import source_push, source_sync, sources
from server.knowledge.app import source_retirements as cleanup
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.assigned_source import assigned_prefix, default_bound_s
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.source_controls import Change, removal_change
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    KnowledgeSource,
    WorkerSourceHistory,
    turn_lease_name,
)
from server.knowledge.store import documents
from server.knowledge.store import source_retirements as queue
from server.knowledge.store import sources as store
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from tests.unit import test_source_worker_ops as ops
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _add
from tests.unit.test_knowledge_sources import fake as fake
from tests.unit.test_source_worker_ops import library as library
from tests.unit.test_source_worker_ops import world as world


def _entry(src: Any) -> queue.Retirement:
    """The entry a removal of `src` queues, homed in a mirror."""
    return queue.Retirement(src.org, src.namespace, src.name, src.source_id, src.kind, "mirror")


def test_mirrored_remove_always_queues_without_counting(
    fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without delete_documents; with it, tests/unit/test_source_remove_privacy.py.
    asyncio.run(sources.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=MIRRORED_ACCESS)
    queued = []

    async def enqueue(src: Any, **_: Any) -> queue.Retirement:
        assert fake.rows[key].active  # durable request precedes inactivation
        queued.append(src.source_id)
        return _entry(src)

    async def forbidden(*args: Any, **kw: Any) -> int:
        raise AssertionError("a mirrored remove must not count documents")

    monkeypatch.setattr(sources, "_queue_removal", enqueue)
    monkeypatch.setattr(store, "count_documents", forbidden)

    async def remove() -> tuple[Any, str]:
        note_budget_shape("")
        out = await sources.handle_knowledge_source_remove(
            KnowledgeSourceRemoveInput(
                org=ORG,
                namespace=NS,
                name="design-decks",
                confirm="design-decks",
            )
        )
        return out, current_budget_shape()

    out, shape = asyncio.run(remove())
    # The request retires nothing itself, so it is held to the op's base budget.
    assert out.documents_pending == 0 and shape == ""
    assert queued == [fake.rows[key].source_id]
    assert not fake.rows[key].active and fake.rows[key].pending_delete
    assert fake.rows[key].credential_enc == fake.rows[key].secret_enc == ""


def test_namespace_retirement_queues_mirrors_before_inactivation(
    fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(sources.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=MIRRORED_ACCESS)
    queued = []

    async def enqueue(src: Any, **_: Any) -> queue.Retirement:
        assert fake.rows[key].active
        queued.append(src.source_id)
        return _entry(src)

    monkeypatch.setattr(sources, "_queue_removal", enqueue)
    assert asyncio.run(sources.deactivate_namespace_sources(ORG, NS)) == ["design-decks"]
    assert queued == [fake.rows[key].source_id]
    assert fake.rows[key].pending_delete


def _seed_worker_row(fake: Any, legacy_only: bool) -> tuple[Any, Any]:
    asyncio.run(sources.handle_knowledge_source_add(_add()))
    native_key = (ORG, NS, "design-decks")
    worker_key = (ORG, NS, "worker-source")
    fake.rows[worker_key] = dataclasses.replace(
        fake.rows[native_key],
        name=worker_key[2],
        source_id=str(UUID(int=2)),
        kind="notion" if legacy_only else "mcp",
        credential_mode="connected" if legacy_only else "worker",
        access=MIRRORED_ACCESS,
        worker_history=WorkerSourceHistory(
            "mcp" if legacy_only else "", "notion" if legacy_only else "mcp", "{}", "[]", "{}"
        ),
    )
    return native_key, worker_key


def _record_queue(fake: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """`_queue_removal` as a recorder that sees the row still active and queues it."""
    queued: list[str] = []

    async def enqueue(src: Any, **_: Any) -> queue.Retirement:
        assert fake.rows[(src.org, src.namespace, src.name)].active
        queued.append(src.source_id)
        return _entry(src)

    monkeypatch.setattr(sources, "_queue_removal", enqueue)
    return queued


@pytest.mark.parametrize("legacy_only", [False, True])
def test_namespace_retirement_retires_a_worker_row_in_place(
    fake: Any, monkeypatch: pytest.MonkeyPatch, legacy_only: bool
) -> None:
    native_key, worker_key = _seed_worker_row(fake, legacy_only)
    before = fake.rows.copy()
    queued = _record_queue(fake, monkeypatch)
    push_retired: list[str] = []

    async def retire_push(src: Any) -> None:
        push_retired.append(src.name)

    monkeypatch.setattr(source_push, "retire", retire_push)
    # A namespace that goes away retires its worker row in place, so erasure proceeds.
    retired = asyncio.run(sources.deactivate_namespace_sources(ORG, NS))
    assert sorted(push_retired) == retired, "every row's push setup is retired"

    assert retired == sorted([native_key[2], worker_key[2]])
    worker = fake.rows[worker_key]
    assert not worker.active and not fake.rows[native_key].active
    assert not worker.credential_enc and not worker.secret_enc
    assert before[worker_key].credential_enc
    assert worker.worker_history == before[worker_key].worker_history
    # Its copies in the mirror are queued for retirement; the namespace source has none.
    assert queued == [worker.source_id] and worker.pending_delete


def test_namespace_retirement_clears_a_crawl_approval_on_a_worker_marked_row(
    fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, worker_key = _seed_worker_row(fake, False)
    fake.rows[worker_key] = dataclasses.replace(
        fake.rows[worker_key],
        credential_mode="crawl",
        approval_enc="sealed-approval",
        registrant_subject="admin",
    )
    _record_queue(fake, monkeypatch)
    asyncio.run(sources.deactivate_namespace_sources(ORG, NS))
    worker = fake.rows[worker_key]
    assert not worker.active and not worker.approval_enc and not worker.registrant_subject


_MIRROR = "mirror-of-the-namespace"
REMOVED_BY = Decided("source_removed")


def _remove_worker(
    fake: Any, monkeypatch: pytest.MonkeyPatch, legacy_only: bool, *, admin: bool, caller: str
) -> tuple[Any, dict[Any, Any]]:
    from server.knowledge.app import connected_accounts, connected_sources, mirrors
    from server.operations.base import Role

    _, worker_key = _seed_worker_row(fake, legacy_only)
    fake.rows[worker_key] = dataclasses.replace(
        fake.rows[worker_key], owner_subject="owner", credential_enc="sealed", active=True
    )
    before = fake.rows.copy()

    async def role(_org: str, _namespace: str, wanted: Role) -> bool:
        return admin or wanted == Role.WRITER

    async def mirror_of(_org: str, _namespace: str) -> str:
        return _MIRROR

    async def copies(_org: str, namespace: str, _tag: str, **_: Any) -> int:
        # Only the mirror's copies are counted, for the `copies` word of the answer.
        assert namespace == _MIRROR, "a worker source counts no documents of its namespace"
        return 1

    caller_auth = object()
    monkeypatch.setattr(sources.authz, "row_in_scope", role)
    monkeypatch.setattr(connected_sources.authz, "row_in_scope", role)
    monkeypatch.setattr(connected_sources, "current_auth", lambda: caller_auth)
    monkeypatch.setattr(connected_sources.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(connected_accounts, "own_subject", AsyncMock(return_value=(ORG, caller)))
    monkeypatch.setattr(mirrors, "live_mirror", mirror_of)
    monkeypatch.setattr(fake, "count_documents", copies)
    return worker_key, before


@pytest.mark.parametrize("legacy_only", [False, True])
@pytest.mark.parametrize(("admin", "caller"), [(True, "someone"), (False, "owner")])
def test_remove_retires_a_worker_row_in_place(
    fake: Any, monkeypatch: pytest.MonkeyPatch, legacy_only: bool, admin: bool, caller: str
) -> None:
    worker_key, before = _remove_worker(fake, monkeypatch, legacy_only, admin=admin, caller=caller)
    queued = _record_queue(fake, monkeypatch)
    name = worker_key[2]
    out = asyncio.run(
        sources.handle_knowledge_source_remove(
            KnowledgeSourceRemoveInput(
                org=ORG, namespace=NS, name=name, confirm=name, delete_documents=True
            )
        )
    )
    # The copies are queued: the delete request is the queue's answer, and the count of
    # the mirror's copies only chooses the answer's word.
    assert (out.documents_pending, out.copies) == (0, "retiring")
    worker = fake.rows[worker_key]
    assert queued == [worker.source_id]
    assert not worker.active and worker.pending_delete
    assert not worker.credential_enc and not worker.secret_enc
    assert worker.worker_history == before[worker_key].worker_history


@pytest.mark.parametrize("mirror", [True, False], ids=["queued", "no-mirror"])
def test_removing_a_retired_worker_row_answers_the_queue(
    fake: Any, monkeypatch: pytest.MonkeyPatch, mirror: bool
) -> None:
    # A retired row's copies are queued again; with no mirror there is nothing to retire.
    worker_key, _ = _remove_worker(fake, monkeypatch, False, admin=True, caller="admin")
    name = worker_key[2]
    fake.rows[worker_key] = dataclasses.replace(
        fake.rows[worker_key], active=False, pending_delete=True
    )
    entry = _entry(fake.rows[worker_key]) if mirror else None
    monkeypatch.setattr(sources, "_queue_removal", AsyncMock(return_value=entry))
    out = asyncio.run(
        sources.handle_knowledge_source_remove(
            KnowledgeSourceRemoveInput(
                org=ORG, namespace=NS, name=name, confirm=name, delete_documents=True
            )
        )
    )
    assert (out.documents_pending, out.copies) == (0, "retiring" if mirror else "none")
    assert fake.rows[worker_key].pending_delete is mirror and not fake.rows[worker_key].active


@pytest.mark.parametrize("standing", ["expired", "lost"])
def test_remove_of_a_worker_row_words_an_owner_standing_refusal_for_the_source(
    fake: Any, monkeypatch: pytest.MonkeyPatch, standing: str
) -> None:
    # An expired sign-in or a lost standing names no connected account a worker source lacks.
    from server.knowledge.app import connected_accounts

    worker_key, before = _remove_worker(fake, monkeypatch, False, admin=False, caller="owner")
    refusal = (
        connected_accounts.unavailable()
        if standing == "expired"
        else connected_accounts.OwnerUnavailable()
    )
    monkeypatch.setattr(connected_accounts, "own_subject", AsyncMock(side_effect=refusal))
    name = worker_key[2]
    remove = sources.handle_knowledge_source_remove(
        KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name=name, confirm=name)
    )
    with pytest.raises(ValidationError, match="^the source's owner account is unavailable$") as no:
        asyncio.run(remove)
    assert no.value.to_detail()["code"] == "CONNECTION_UNAVAILABLE"
    assert fake.rows == before


def test_remove_of_a_worker_row_refuses_a_writer_who_is_not_its_owner(
    fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_key, before = _remove_worker(fake, monkeypatch, False, admin=False, caller="someone")
    name = worker_key[2]
    remove = sources.handle_knowledge_source_remove(
        KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name=name, confirm=name)
    )
    with pytest.raises(ValidationError, match="the source's owner account is unavailable") as no:
        asyncio.run(remove)
    assert no.value.to_detail()["code"] == "CONNECTION_UNAVAILABLE"
    assert fake.rows == before


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> Any:
    world = SimpleNamespace(
        items=[],
        pending=set(),
        current={},
        docs={},
        retired=[],
        owed={},
        cursor="",
        failures=[],
        busy=set(),
        cleared=[],
        identities=[],
        # An assigned source's live copies by source id, each bulk delete's addresses, and
        # a copy that lands between a retirement's last page and the clearing scan.
        copies={},
        pages=[],
        late={},
        # Under the Postgres authority, by prefix: the live copies whose newest commit
        # has not reached ClickHouse yet, and the tombstones whose own has not. `calls`
        # logs the copy reads and the bulk deletes in order; `owed_hook` runs at the
        # start of each read of what is owed.
        owed_copies={},
        owed_tombstones={},
        calls=[],
        owed_hook=None,
        audits=[],
        # The change a removal for good wrote, by source id; none: a restorable removal.
        removals={},
        decided=[],  # how each retirement of a mirrored entry's documents was decided
    )

    def row(item: queue.Retirement) -> dict[str, Any]:
        # A mirrored entry as the previous build queued it: neither a reason nor a time.
        stamped = {"reason": item.reason, "queued_at": item.queued_at} if item.queued_at else {}
        return {
            "org": item.org,
            "namespace": item.home,
            "state_key": item.key,
            "org_cursor": hashlib.sha256(item.org.encode()).hexdigest().upper(),
            "detail": json.dumps(
                {
                    "namespace": item.namespace,
                    "name": item.name,
                    "source_id": item.source_id,
                    "kind": item.kind,
                    **stamped,
                }
            ),
        }

    async def copies(org: str, ns: str, source_id: str, after: str, limit: int) -> list[str]:
        world.calls.append(("assigned_copies", limit))
        if limit == 1 and source_id in world.late:
            world.copies[source_id].append(world.late.pop(source_id))
        return sorted(uri for uri in world.copies.get(source_id, []) if uri > after)[:limit]

    async def count_copies(org: str, ns: str, source_id: str) -> int:
        world.calls.append(("count_assigned_copies",))
        return len(world.copies.get(source_id, []))

    async def held(org: str, ns: str, source_id: str, uris: list[str]) -> list[str]:
        if uris:  # as the store's: no statement for no address
            world.calls.append(("assigned_held", sorted(uris)))
        return sorted(set(uris) & set(world.copies.get(source_id, [])))

    async def copies_owed(
        org: str,
        ns: str,
        prefix: str,
        actor: str,
        after: str,
        limit: int,
        *,
        tombstones: bool = False,
    ) -> list[str]:
        assert actor == cleanup.SYNC_WORKER_ACTOR
        world.calls.append(("copies_owed", tombstones, limit))
        if world.owed_hook is not None:
            world.owed_hook(tombstones)
        owed = list(world.owed_copies.get(prefix, []))
        if tombstones:
            owed += world.owed_tombstones.get(prefix, [])
        return sorted(uri for uri in owed if uri > after)[:limit]

    async def bulk_delete(input: Any, **_: Any) -> None:
        world.calls.append(("bulk_delete", list(input.source_uris)))
        world.pages.append(list(input.source_uris))
        # A tombstone over the newest commit: the copy leaves ClickHouse's live rows and
        # what is owed alike.
        for held in [*world.copies.values(), *world.owed_copies.values()]:
            held[:] = [uri for uri in held if uri not in input.source_uris]

    async def audit_emit(event: str, **fields: Any) -> str:
        world.audits.append((event, fields.get("subject")))
        return ""

    async def page(after: tuple[str, str]) -> Any:
        rows = [row(i) for i in world.items if i.source_id in world.pending]
        return sorted(
            [r for r in rows if (r["state_key"], r["org_cursor"]) > after],
            key=lambda r: (r["state_key"], r["org_cursor"]),
        )[: queue.PAGE_SIZE]

    async def pending(item: queue.Retirement) -> bool:
        return item.source_id in world.pending

    async def write(item: queue.Retirement, *, pending: bool) -> None:
        assert not pending
        world.pending.remove(item.source_id)
        world.cleared.append(item.source_id)

    async def latest(org: str, ns: str, name: str) -> Any:
        return world.current.get((org, ns, name))

    async def docs(org: str, ns: str, tag: str) -> Any:
        return [{"source_uri": uri} for uri in world.docs.get((org, ns, tag), [])]

    async def count(org: str, ns: str, tag: str) -> int:
        return len(await docs(org, ns, tag))

    async def retire(src: Any, uri: str, *, decided: Any) -> bool:
        key = (src.org, src.mirror, "source-id:" + src.source_id)
        world.docs[key].remove(uri)
        world.retired.append((key, uri))
        world.decided.append(decided)
        return True

    async def owed(org: str, ns: str, suffix: str) -> str:
        return world.owed.get(suffix.removeprefix("#"), "")

    async def insert(src: Any) -> None:
        world.current[(src.org, src.namespace, src.name)] = src

    @contextlib.asynccontextmanager
    async def lease(name: str, **kw: Any) -> Any:
        if name in world.busy:
            raise cleanup.leases.LeaseBusy(name)
        yield None

    @contextlib.asynccontextmanager
    async def sources_lease(*args: Any, **kw: Any) -> Any:
        yield None

    async def no_erasure(*args: Any) -> None:
        pass

    async def no_assigned_source(after: tuple[str, str, str]) -> list[Any]:
        return []

    async def removal_change_of(src: Any) -> Any:
        return world.removals.get(src.source_id)

    monkeypatch.setattr(cleanup.store, "assigned_sources_page", no_assigned_source)
    monkeypatch.setattr(cleanup, "removal_change_of", removal_change_of)
    monkeypatch.setattr(queue, "page", page)
    monkeypatch.setattr(queue, "pending", pending)
    monkeypatch.setattr(queue, "write", write)
    monkeypatch.setattr(cleanup.store, "latest_source", latest)
    monkeypatch.setattr(cleanup.store, "source_documents", docs)
    monkeypatch.setattr(cleanup.store, "count_documents", count)
    monkeypatch.setattr(cleanup.store, "insert_source", insert)
    monkeypatch.setattr(cleanup.store, "assigned_copies", copies)
    monkeypatch.setattr(cleanup.store, "count_assigned_copies", count_copies)
    monkeypatch.setattr(cleanup.store, "assigned_held", held)
    monkeypatch.setattr(cleanup.documents, "copies_owed", copies_owed)
    monkeypatch.setattr(cleanup.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(cleanup.audit, "emit", audit_emit)
    monkeypatch.setattr(cleanup.documents, "publications_owed", owed)
    monkeypatch.setattr(cleanup.source_sync, "retire", retire)
    monkeypatch.setattr(cleanup.leases, "cluster_lease", lease)
    monkeypatch.setattr(sources, "sources_lease", sources_lease)
    monkeypatch.setattr(sources, "_require_no_erasure", no_erasure)
    monkeypatch.setattr(cleanup.pass_context, "resume_cursor", lambda: world.cursor)
    monkeypatch.setattr(cleanup.pass_context, "set_cursor", lambda s: setattr(world, "cursor", s))
    monkeypatch.setattr(
        cleanup.pass_context, "note_failure", lambda e, what: world.failures.append(str(e))
    )
    monkeypatch.setattr(
        cleanup, "set_worker_identity", lambda *a, **kw: world.identities.append((a, kw))
    )
    return world


def _item(n: int = 1, **kw: Any) -> queue.Retirement:
    return queue.Retirement(
        org=kw.get("org", "acme"),
        namespace="team",
        name=kw.get("name", "decks"),
        source_id=str(UUID(int=n)),
        kind="gdrive",
        home=kw.get("home", "acl-" + "a" * 24),
    )


def _put(work: Any, item: queue.Retirement, *uris: str) -> None:
    work.items.append(item)
    work.pending.add(item.source_id)
    work.docs[(item.org, item.home, "source-id:" + item.source_id)] = list(uris)


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).replace(microsecond=0).isoformat()


def _assigned(n: int = 1, *, age: float) -> queue.Retirement:
    """The entry of a source assigned to a worker subject, queued `age` seconds ago: its
    home is its namespace."""
    return queue.Retirement(
        "acme", "team", "notes", str(UUID(int=n)), "mcp", "team", queued_at=_ago(age)
    )


def _put_assigned(work: Any, item: queue.Retirement, *uris: str) -> None:
    work.items[:] = [i for i in work.items if i.source_id != item.source_id] + [item]
    work.pending.add(item.source_id)
    work.copies.setdefault(item.source_id, []).extend(uris)


def _clear_bound() -> float:
    return cleanup.settings.knowledge_source_sync_max_pass_seconds + cleanup.CLEAR_MARGIN_SECONDS


def test_an_entry_is_cleared_only_after_an_empty_scan_and_its_age(work: Any) -> None:
    young = _assigned(age=0)
    _put_assigned(work, young, "source-doc:a", "source-doc:b")
    asyncio.run(cleanup.run_once())
    # The copies go at once, in one page; the entry waits for an upload still in flight.
    assert work.pages == [["source-doc:a", "source-doc:b"]]
    assert work.copies[young.source_id] == [] and work.retired == []
    assert work.pending == {young.source_id} and work.cleared == []
    # An empty range just short of the bound clears nothing either.
    _put_assigned(work, _assigned(age=_clear_bound() - 30))
    asyncio.run(cleanup.run_once())
    assert work.pending == {young.source_id} and work.cleared == []
    # Past the bound, a copy that landed since the last page keeps the entry a pass more.
    aged = _assigned(age=_clear_bound() + 30)
    _put_assigned(work, aged)
    work.late[aged.source_id] = "source-doc:late"
    asyncio.run(cleanup.run_once())
    assert work.copies[aged.source_id] == ["source-doc:late"]
    assert work.pending == {aged.source_id} and work.cleared == []
    asyncio.run(cleanup.run_once())
    assert work.pages[-1] == ["source-doc:late"] and work.copies[aged.source_id] == []
    assert work.cleared == [aged.source_id] and work.pending == set()
    assert work.failures == []
    # The entry ran under its namespace, the home of an assigned source's copies.
    assert work.identities[-1] == ((cleanup.WORKER,), {"org": "acme", "namespace": "team"})


def test_an_assigned_source_retires_by_pages_inside_the_pass_time(
    work: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _assigned(age=_clear_bound() + 30)
    uris = [f"source-doc:{n:04d}" for n in range(cleanup.ASSIGNED_PAGE * 2 + 3)]
    _put_assigned(work, item, *uris)
    # The per-pass document count of a mirrored source does not bound these pages.
    monkeypatch.setattr(cleanup.settings, "knowledge_source_retire_documents_per_pass", 1)
    asyncio.run(cleanup.run_once())
    assert [len(page) for page in work.pages] == [cleanup.ASSIGNED_PAGE, cleanup.ASSIGNED_PAGE, 3]
    assert work.cleared == [item.source_id]
    # A pass out of time stops after the page in hand and leaves the entry pending.
    _put_assigned(work, item, *uris)
    monkeypatch.setattr(cleanup.PassBudget, "exhausted", lambda self: len(work.pages) > 3)
    asyncio.run(cleanup.run_once())
    assert len(work.pages) == 4 and len(work.copies[item.source_id]) == cleanup.ASSIGNED_PAGE + 3
    assert work.pending == {item.source_id} and work.cleared == [item.source_id]


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the Postgres authority: the retirement reads what is owed (`work` fakes it)."""
    monkeypatch.setattr(cleanup, "pg", SimpleNamespace(enabled=lambda: True))


def _owed(work: Any, item: queue.Retirement, *names: str) -> list[str]:
    """Put copies of `item`'s source whose newest commit has not reached ClickHouse
    yet; answers their addresses."""
    uris = [assigned_prefix(item.source_id) + name for name in names]
    work.owed_copies.setdefault(assigned_prefix(item.source_id), []).extend(uris)
    return uris


def _reads(work: Any) -> list[Any]:
    return [call[0] if call[0] != "bulk_delete" else call for call in work.calls]


@pytest.mark.usefixtures("postgres")
def test_a_removed_sources_owed_copy_is_retired_in_the_request(work: Any) -> None:
    item = _assigned(age=0)
    late = _owed(work, item, "late")
    assert asyncio.run(cleanup.retire_removed(item.source())) == 0
    assert work.pages == [late]
    ((event, subject),) = work.audits
    assert subject.pop("pass_id").startswith("p_")  # the pass its records name
    assert (event, subject) == (
        "knowledge.delete",
        {
            "source_id": item.source_id,
            "source_name": item.name,
            "documents": 1,
            "reason": queue.REMOVED,
            "mechanism": "source_removed",
            "address_sha256s": [address_sha256(late[0])],
        },
    )


@pytest.mark.usefixtures("postgres")
def test_retire_copies_pages_clickhouse_then_postgres(work: Any) -> None:
    item = _assigned(age=0)
    prefix = assigned_prefix(item.source_id)
    _put_assigned(work, item, prefix + "a")
    _owed(work, item, "a", "b")  # a's newest commit is owed too
    assert asyncio.run(cleanup.retire_copies(item, lambda: False, REMOVED_BY))
    assert _reads(work) == [
        "assigned_copies",
        ("bulk_delete", [prefix + "a"]),
        "copies_owed",
        ("bulk_delete", [prefix + "b"]),
    ]
    # Out of time after a full page of owed copies: the next call goes on past it.
    work.pages.clear()
    _owed(work, item, *(f"{n:04d}" for n in range(cleanup.ASSIGNED_PAGE + 1)))
    assert not asyncio.run(cleanup.retire_copies(item, lambda: bool(work.pages), REMOVED_BY))
    assert [len(page) for page in work.pages] == [cleanup.ASSIGNED_PAGE]
    assert asyncio.run(cleanup.retire_copies(item, lambda: False, REMOVED_BY))
    assert work.pages[-1] == [prefix + f"{cleanup.ASSIGNED_PAGE:04d}"]
    assert work.owed_copies[prefix] == []


@pytest.mark.usefixtures("postgres")
@pytest.mark.parametrize("reason", [queue.REMOVED, queue.REVOKED, queue.EXPIRED])
def test_every_reason_retires_owed_copies(work: Any, reason: str) -> None:
    item = dataclasses.replace(_assigned(age=_clear_bound() + 30), reason=reason)
    _put_assigned(work, item)
    late = _owed(work, item, "late")
    asyncio.run(cleanup.run_once())
    assert work.pages == [late]
    assert work.cleared == [item.source_id] and work.failures == []


@pytest.mark.usefixtures("postgres")
def test_the_owed_pages_wait_for_time_left(work: Any) -> None:
    # The ClickHouse pages end on a short page after the bound passed: no page of owed
    # copies is read or retired past it, and the next call goes on from there.
    item = _assigned(age=0)
    prefix = assigned_prefix(item.source_id)
    _put_assigned(work, item, prefix + "a")
    owed = _owed(work, item, "b")
    assert not asyncio.run(cleanup.retire_copies(item, lambda: bool(work.pages), REMOVED_BY))
    assert _reads(work) == ["assigned_copies", ("bulk_delete", [prefix + "a"])]
    assert asyncio.run(cleanup.retire_copies(item, lambda: False, REMOVED_BY))
    assert work.pages[-1] == owed


def test_clickhouse_alone_reads_nothing_owed(work: Any) -> None:
    item = _assigned(age=0)
    prefix = assigned_prefix(item.source_id)
    _put_assigned(work, item, prefix + "a")
    assert asyncio.run(cleanup.retire_copies(item, lambda: True, REMOVED_BY))
    assert _reads(work) == ["assigned_copies", ("bulk_delete", [prefix + "a"])]


@pytest.mark.usefixtures("postgres")
def test_copies_at_reads_postgres_first(work: Any) -> None:
    item = _assigned(age=0)
    prefix = assigned_prefix(item.source_id)
    _put_assigned(work, item, prefix + "a", prefix + "c")
    owed = _owed(work, item, "b", "c")
    asked = [prefix + name for name in ("a", "b", "c", "d")]
    order: list[str] = []

    async def owed_at(org: str, ns: str, uris: list[str], actor: str) -> list[str]:
        assert actor == cleanup.SYNC_WORKER_ACTOR
        order.append("copies_owed_at")
        return sorted(set(uris) & set(owed))

    async def held(org: str, ns: str, source_id: str, uris: list[str]) -> list[str]:
        order.append("assigned_held")
        return sorted(set(uris) & set(work.copies[source_id]))

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(cleanup.documents, "copies_owed_at", owed_at)
        patched.setattr(cleanup.store, "assigned_held", held)
        found = asyncio.run(cleanup.copies_at(item, asked))
    assert found == [prefix + "a", prefix + "b", prefix + "c"]
    assert order == ["copies_owed_at", "assigned_held"]


@pytest.mark.usefixtures("postgres")
def test_settled_keeps_an_entry_while_a_copy_is_owed(work: Any) -> None:
    item = _assigned(age=_clear_bound() + 30)
    _put_assigned(work, item)

    def commit_after_the_pages(tombstones: bool) -> None:
        if tombstones:  # the clear check: a commit landed after the pages read Postgres
            _owed(work, item, "late")
            work.owed_hook = None

    work.owed_hook = commit_after_the_pages
    asyncio.run(cleanup.run_once())
    assert work.pending == {item.source_id} and work.cleared == [] and work.failures == []
    assert work.pages == []
    assert work.calls[-1] == ("copies_owed", True, 1)  # Postgres first, then no more
    asyncio.run(cleanup.run_once())
    assert work.pages == [[assigned_prefix(item.source_id) + "late"]]
    assert work.cleared == [item.source_id] and work.failures == []


@pytest.mark.usefixtures("postgres")
def test_a_copy_published_between_the_reads_keeps_the_entry(work: Any) -> None:
    item = _assigned(age=_clear_bound() + 30)
    _put_assigned(work, item)
    late = assigned_prefix(item.source_id) + "late"

    def publish(tombstones: bool) -> None:
        if tombstones:  # committed after the pages, published while the check reads Postgres
            work.copies[item.source_id].append(late)
            work.owed_hook = None

    work.owed_hook = publish
    asyncio.run(cleanup.run_once())
    # Read after Postgres, ClickHouse lists it.
    assert work.calls[-2:] == [("copies_owed", True, 1), ("assigned_copies", 1)]
    assert work.pending == {item.source_id} and work.cleared == [] and work.failures == []
    asyncio.run(cleanup.run_once())
    assert work.pages == [[late]]
    assert work.cleared == [item.source_id]


@pytest.mark.usefixtures("postgres")
def test_an_owed_tombstone_keeps_the_entry(work: Any) -> None:
    # A retirement tombstoned a copy whose newest commit was owed, and neither that
    # commit nor the tombstone has reached ClickHouse: clearing now would let the live
    # commit land later with nothing over it.
    item = _assigned(age=_clear_bound() + 30)
    _put_assigned(work, item)
    prefix = assigned_prefix(item.source_id)
    work.owed_tombstones[prefix] = [prefix + "late"]
    asyncio.run(cleanup.run_once())
    assert work.pages == []  # a tombstone is not retired again
    assert work.pending == {item.source_id} and work.cleared == [] and work.failures == []
    work.owed_tombstones[prefix] = []  # published
    asyncio.run(cleanup.run_once())
    assert work.cleared == [item.source_id] and work.failures == []


@pytest.mark.usefixtures("postgres")
def test_a_young_entry_sends_no_backstop_statement(work: Any) -> None:
    item = _assigned(age=0)
    _put_assigned(work, item)
    asyncio.run(cleanup.run_once())
    assert work.pending == {item.source_id}
    assert [c for c in work.calls if c[0] == "copies_owed"] == [
        ("copies_owed", False, cleanup.ASSIGNED_PAGE)
    ]


@pytest.mark.usefixtures("postgres")
def test_retire_removed_counts_a_copy_only_postgres_holds(work: Any) -> None:
    item = _assigned(age=0)
    work.busy.add(turn_lease_name(item.org, item.namespace, item.name))  # a sync turn runs
    prefix = assigned_prefix(item.source_id)
    _put_assigned(work, item, prefix + "a")
    _owed(work, item, "a", "b")
    assert asyncio.run(cleanup.retire_removed(item.source())) == 2
    assert work.calls == [
        ("copies_owed", False, cleanup.ASSIGNED_PAGE),
        ("assigned_held", [prefix + "a", prefix + "b"]),
        ("count_assigned_copies",),
    ]
    work.calls.clear()
    work.owed_copies.clear()
    assert asyncio.run(cleanup.retire_removed(item.source())) == 1
    assert [c[0] for c in work.calls] == ["copies_owed", "count_assigned_copies"]


@pytest.mark.usefixtures("postgres")
def test_retire_removed_counts_a_copy_published_during_its_reads(work: Any) -> None:
    item = _assigned(age=0)
    work.busy.add(turn_lease_name(item.org, item.namespace, item.name))
    prefix = assigned_prefix(item.source_id)
    _put_assigned(work, item, prefix + "a")
    late = _owed(work, item, "b")[0]

    def publish(tombstones: bool) -> None:
        work.copies[item.source_id].append(late)
        work.owed_copies[prefix].clear()

    work.owed_hook = publish
    assert asyncio.run(cleanup.retire_removed(item.source())) == 2


def test_copies_owed_sends_nothing_on_clickhouse_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg
    from server.knowledge.store import pg_documents

    async def refused(*args: Any) -> Any:
        raise AssertionError("no Postgres statement on ClickHouse alone")

    monkeypatch.setattr(pg, "fetch", refused)
    assert not pg.enabled()
    owed = documents.copies_owed("acme", "team", "source-doc:x:", "sync", "", 5)
    assert asyncio.run(owed) == []
    owed_at = documents.copies_owed_at("acme", "team", ["source-doc:x:a"], "sync")
    assert asyncio.run(owed_at) == []
    prefixes = documents.prefixes_owed("acme", "team", ["source-doc:x:"], "sync")
    assert asyncio.run(prefixes) == set()
    calls: list[Any] = []

    async def owed_heads(*args: Any, **kw: Any) -> list[str]:
        calls.append((args, kw))
        return ["source-doc:x:a"]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "owed_heads", owed_heads)
    owed = documents.copies_owed("acme", "team", "source-doc:x:", "sync", "a", 5, tombstones=True)
    assert asyncio.run(owed) == ["source-doc:x:a"]
    assert calls == [(("acme", "team", "source-doc:x:", "sync", "a", 5), {"tombstones": True})]
    calls.clear()
    monkeypatch.setattr(pg_documents, "owed_heads_at", owed_heads)
    owed_at = documents.copies_owed_at("acme", "team", ["source-doc:x:a"], "sync")
    assert asyncio.run(owed_at) == ["source-doc:x:a"]
    assert asyncio.run(documents.copies_owed_at("acme", "team", [], "sync")) == []
    assert calls == [(("acme", "team", ["source-doc:x:a"], "sync"), {})]
    calls.clear()

    async def owed_prefixes(*args: Any, **kw: Any) -> set[str]:
        calls.append((args, kw))
        return {"source-doc:x:"}

    monkeypatch.setattr(pg_documents, "owed_prefixes", owed_prefixes)
    prefixes = documents.prefixes_owed("acme", "team", ["source-doc:x:", "source-doc:y:"], "sync")
    assert asyncio.run(prefixes) == {"source-doc:x:"}
    assert asyncio.run(documents.prefixes_owed("acme", "team", [], "sync")) == set()
    assert calls == [(("acme", "team", ["source-doc:x:", "source-doc:y:"], "sync"), {})]


def test_an_active_assignment_of_the_same_id_is_never_retired(work: Any) -> None:
    # The entry is queued before the row goes inactive: a crash between the two retires
    # nothing.
    item = _assigned(age=_clear_bound() + 30)
    _put_assigned(work, item, "source-doc:a")
    work.current[(item.org, item.namespace, item.name)] = dataclasses.replace(
        item.source(), active=True
    )
    asyncio.run(cleanup.run_once())
    assert work.pages == [] and work.pending == {item.source_id}


def test_a_mirrored_entry_still_retires_as_before(work: Any) -> None:
    # Queued by the previous build: under a mirror, with neither a reason nor a time.
    item = _item()
    _put(work, item, "address#id")
    retired = dataclasses.replace(item.source(), active=False, pending_delete=True)
    work.current[(item.org, item.namespace, item.name)] = retired
    asyncio.run(cleanup.run_once())
    key = (item.org, item.home, "source-id:" + item.source_id)
    # One document at a time by its source-id tag, no page, and cleared with no wait.
    assert work.retired == [(key, "address#id")] and work.pages == []
    assert work.cleared == [item.source_id] and work.failures == []
    assert work.current[(item.org, item.namespace, item.name)].pending_delete is False


def test_an_entry_is_filed_under_a_mirror_or_its_sources_own_namespace() -> None:
    mirrored, assigned = _item(), _assigned(age=0)
    assert not mirrored.assigned and assigned.assigned

    def stored(item: queue.Retirement, namespace: str, **detail: Any) -> dict[str, Any]:
        fields = {
            "namespace": item.namespace,
            "name": item.name,
            "source_id": item.source_id,
            "kind": item.kind,
            **detail,
        }
        return {
            "org": item.org,
            "namespace": namespace,
            "state_key": item.key,
            "detail": json.dumps(fields),
        }

    # A mirrored entry the previous build queued reads as a removal with no time.
    assert queue.from_row(stored(mirrored, mirrored.home)) == mirrored
    stamp = {"reason": "removed", "queued_at": assigned.queued_at}
    assert queue.from_row(stored(assigned, "team", **stamp)) == assigned
    refused = [
        stored(assigned, "team"),  # a namespace home with no time is never cleared
        stored(assigned, "team", queued_at="yesterday"),
        stored(assigned, "team", queued_at="2026-01-02T03:04:05"),  # no zone
        stored(assigned, "other-team", **stamp),  # another namespace is no home
    ]
    for row in refused:
        with pytest.raises(ValueError, match="SYNC_FAILED"):
            queue.from_row(row)
    with pytest.raises(ValueError, match="SYNC_FAILED"):
        asyncio.run(queue.write(dataclasses.replace(assigned, queued_at=""), pending=True))
    with pytest.raises(ValueError, match="SYNC_FAILED"):
        asyncio.run(queue.write(dataclasses.replace(mirrored, home="other-team"), pending=True))


def test_replacement_preserves_old_cleanup_and_new_documents(work: Any) -> None:
    old, new = _item(), _item(2)
    _put(work, old, "old-address#old-id")
    work.current[(new.org, new.namespace, new.name)] = dataclasses.replace(
        new.source(), active=True
    )
    new_key = (new.org, new.home, "source-id:" + new.source_id)
    work.docs[new_key] = ["same-address#new-id"]
    asyncio.run(cleanup.run_once())
    assert work.docs[new_key] == ["same-address#new-id"]
    assert work.cleared == [old.source_id]
    assert work.current[(new.org, new.namespace, new.name)].active
    assert work.identities == [((cleanup.WORKER,), {"org": old.org, "namespace": old.home})]


@pytest.mark.parametrize("active_at", ["never", "start", "finish"])
def test_pending_mirror_retirement_rechecks_an_active_worker_row(
    work: Any, monkeypatch: pytest.MonkeyPatch, active_at: str
) -> None:
    # A retired worker row's copies go like a native row's; an active registration of the
    # same id stops the retirement wherever it is found.
    item = _item()
    _put(work, item, "private-address")
    retired = dataclasses.replace(
        item.source(),
        active=False,
        pending_delete=True,
        worker_history=WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}"),
    )
    active = dataclasses.replace(retired, active=True)
    rereads = iter(
        [active if active_at == "start" else retired, active if active_at == "finish" else retired]
    )
    key = (item.org, item.namespace, item.name)

    async def latest(*_args: Any) -> Any:
        current = next(rereads)
        work.current[key] = current
        return current

    monkeypatch.setattr(cleanup.store, "latest_source", latest)
    asyncio.run(cleanup.run_once())

    assert len(work.retired) == (0 if active_at == "start" else 1)
    assert work.pending == ({item.source_id} if active_at != "never" else set())
    assert work.current[key].pending_delete is (active_at != "never")


def test_crash_before_inactivation_never_deletes_active_source(work: Any) -> None:
    item = _item()
    _put(work, item, "private-address")
    work.current[(item.org, item.namespace, item.name)] = dataclasses.replace(
        item.source(), active=True
    )
    asyncio.run(cleanup.run_once())
    assert work.retired == [] and work.pending == {item.source_id}


@pytest.mark.parametrize("owed", ["owed", "parked"])
def test_zero_clickhouse_documents_cannot_clear_pending_publication(work: Any, owed: str) -> None:
    item = _item()
    _put(work, item)
    work.owed[item.source_id] = owed
    asyncio.run(cleanup.run_once())
    assert work.pending == {item.source_id}
    assert work.failures == ["SYNC_FAILED"]
    work.owed.clear()
    asyncio.run(cleanup.run_once())
    assert work.cleared == [item.source_id]


def test_independent_bound_rotates_to_next_stopped_source(
    work: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _item(), _item(2, name="notes")
    _put(work, first, "one", "two")
    _put(work, second, "three")
    monkeypatch.setattr(cleanup.settings, "knowledge_source_retire_documents_per_pass", 1)
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["one"]
    assert "acl-" not in work.cursor
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["one", "three"]
    assert first.source_id in work.pending and second.source_id not in work.pending


def test_long_org_cannot_overflow_the_persistent_cursor(
    work: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _item(org="x" * 2048), _item(2, name="notes")
    _put(work, first, "one", "two")
    _put(work, second, "three")
    monkeypatch.setattr(cleanup.settings, "knowledge_source_retire_documents_per_pass", 1)
    asyncio.run(cleanup.run_once())
    assert len(work.cursor) < cleanup.pass_context.MAX_CURSOR
    assert first.org not in work.cursor
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["one", "three"]


def test_a_page_of_active_markers_cannot_starve_a_stopped_source(work: Any) -> None:
    for n in range(1, queue.PAGE_SIZE + 1):
        item = _item(n, name=f"source-{n}")
        _put(work, item, "kept")
        work.current[(item.org, item.namespace, item.name)] = dataclasses.replace(
            item.source(), active=True
        )
    stopped = _item(queue.PAGE_SIZE + 1, name="stopped")
    _put(work, stopped, "removed")
    asyncio.run(cleanup.run_once())
    assert work.retired == [] and work.cursor
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["removed"]
    assert stopped.source_id not in work.pending


def test_busy_source_does_not_hold_back_another_source(work: Any) -> None:
    first, second = _item(), _item(2, name="notes")
    _put(work, first, "kept")
    _put(work, second, "removed")
    work.busy.add(cleanup.turn_lease_name(first.org, first.namespace, first.name))
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["removed"]
    assert work.pending == {first.source_id}


def test_failed_source_reports_only_a_code_and_other_cleanup_continues(
    work: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    first, second = _item(), _item(2, name="notes")
    _put(work, first, "private-file-a")
    _put(work, second, "removed")
    retire = cleanup.source_sync.retire

    async def fail(src: Any, uri: str, **kw: Any) -> bool:
        if src.source_id == first.source_id:
            raise ValueError("private-file-a")
        return bool(await retire(src, uri, **kw))

    monkeypatch.setattr(cleanup.source_sync, "retire", fail)
    asyncio.run(cleanup.run_once())
    assert work.failures == ["SYNC_FAILED"] and "private-file-a" not in caplog.text
    assert [uri for _, uri in work.retired] == ["removed"]
    assert work.pending == {first.source_id}


@pytest.mark.parametrize("fence_at", [1, 2])
def test_erasure_fence_prevents_queue_resurrection(
    work: Any, monkeypatch: pytest.MonkeyPatch, fence_at: int
) -> None:
    item = _item()
    _put(work, item)
    calls = []

    async def fenced(*args: Any) -> None:
        calls.append(args)
        if len(calls) == fence_at:
            raise RuntimeError("private backend detail")

    monkeypatch.setattr(sources, "_require_no_erasure", fenced)
    asyncio.run(cleanup.run_once())
    assert work.cleared == [] and work.failures == ["SYNC_FAILED"]


def test_failed_enqueue_keeps_source_active(fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(sources.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=MIRRORED_ACCESS)
    before = fake.rows[key]

    async def failed(src: Any, **_: Any) -> queue.Retirement:
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(sources, "_queue_removal", failed)
    with pytest.raises(RuntimeError, match="queue unavailable"):
        asyncio.run(
            sources.handle_knowledge_source_remove(
                KnowledgeSourceRemoveInput(
                    org=ORG,
                    namespace=NS,
                    name="design-decks",
                    confirm="design-decks",
                )
            )
        )
    assert fake.rows[key] == before


@pytest.mark.parametrize("wrap", ["empty", "short"])
def test_cursor_wrap_survives_the_actual_supervisor_handoff(
    work: Any, monkeypatch: pytest.MonkeyPatch, wrap: str
) -> None:
    from server.workers import pass_context, supervisor

    state = supervisor.LoopState(cursor=json.dumps([_item().key, "F" * 64]))
    if wrap == "short":
        active = _item(2)
        _put(work, active, "kept")
        work.current[(active.org, active.namespace, active.name)] = dataclasses.replace(
            active.source(),
            active=True,
        )
    saved = []
    monkeypatch.setattr(supervisor.status_store, "record_pass", lambda name, **kw: saved.append(kw))
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: state.cursor)

    async def run() -> None:
        context = pass_context.PassContext(worker=cleanup.WORKER)
        monkeypatch.setattr(
            pass_context, "set_cursor", lambda value: setattr(context, "cursor", value)
        )
        await cleanup.run_once()
        supervisor._record_status_row(
            cleanup.WORKER,
            started=cleanup.time.monotonic(),
            success=True,
            partial=context,
            state=state,
        )

    asyncio.run(run())
    assert state.cursor == json.dumps(["", ""])
    assert saved[-1]["resume_cursor"] == state.cursor
    stopped = _item(0, name="notes")
    _put(work, stopped, "removed")
    asyncio.run(run())
    assert [uri for _, uri in work.retired] == ["removed"]


@pytest.mark.parametrize("sync_enabled", [False, True])
@pytest.mark.parametrize("auth_required", [False, True])
def test_retirement_worker_runs_independently_of_content_sync_and_auth(
    monkeypatch: pytest.MonkeyPatch, sync_enabled: bool, auth_required: bool
) -> None:
    from server.knowledge.workers import source_retirements
    from server.workers import registry

    monkeypatch.setattr(cleanup.settings, "knowledge_source_sync_enabled", sync_enabled)
    monkeypatch.setattr(cleanup.settings, "auth_required", auth_required)
    worker = next(w for w in registry.enabled_workers() if w.name == "knowledge_source_retire")
    assert worker.pass_callable is source_retirements.run_pass
    assert worker.deadline_seconds() == 60
    assert worker.interval_seconds == cleanup.settings.knowledge_source_sync_interval_seconds
    assert (
        worker.idle_interval_seconds == cleanup.settings.knowledge_source_sync_idle_interval_seconds
    )


# -- copies nobody verified within the age bound ---------------------------------------

MAX_AGE = 7 * 86_400


def _org_hash(org: str) -> str:
    return hashlib.sha256(org.encode()).hexdigest().upper()


@pytest.fixture
def parked(world: Any, library: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The worker ops' world with the retirement queue and what a pass itself reads: the
    registry page, the turn leases, the resume cursor and the clock."""
    seen = SimpleNamespace(entries={}, cursor="", failures=[], scans=[], created={})

    async def write(item: queue.Retirement, *, pending: bool, ch: Any = None) -> None:
        if pending:
            seen.entries[item.source_id] = item
        else:
            seen.entries.pop(item.source_id, None)

    async def pending(item: queue.Retirement) -> bool:
        return item.source_id in seen.entries

    async def retiring(src: Any) -> bool:
        return src.source_id in seen.entries

    async def page(after: tuple[str, str]) -> list[dict[str, Any]]:
        rows = [
            {
                "org": item.org,
                "namespace": item.home,
                "state_key": item.key,
                "org_cursor": _org_hash(item.org),
                "detail": json.dumps(
                    {
                        "namespace": item.namespace,
                        "name": item.name,
                        "source_id": item.source_id,
                        "kind": item.kind,
                        "reason": item.reason,
                        "queued_at": item.queued_at,
                    }
                ),
            }
            for item in seen.entries.values()
        ]
        return sorted(
            (r for r in rows if (r["state_key"], r["org_cursor"]) > after),
            key=lambda r: (r["state_key"], r["org_cursor"]),
        )

    async def sources_page(after: tuple[str, str, str]) -> list[store.AssignedRow]:
        seen.scans.append(after)
        rows = sorted(
            (
                store.AssignedRow(
                    row.org,
                    row.namespace,
                    row.name,
                    row.source_id,
                    seen.created.get(row.name, ops.START),
                    _org_hash(row.org),
                    # As the statement reads it: the one flag of the stored config.
                    json.loads(json.loads(row.worker_history.config_json)["worker_assignment"])[
                        "paused"
                    ],
                )
                for row in world.rows.values()
                if row.active
            ),
            key=lambda r: (r.org_cursor, r.namespace, r.name),
        )
        past = [r for r in rows if (r.org_cursor, r.namespace, r.name) > after]
        return past[: world.ASSIGNED_PAGE_SIZE]

    async def latest(org: str, namespace: str, name: str) -> Any:
        return world.rows.get(name)

    async def live(name: str) -> bool:
        held = await world.turn_holder(name)
        return held is not None and not held.stale

    @contextlib.asynccontextmanager
    async def lease(name: str, **kw: Any) -> Any:
        if await live(name):
            raise cleanup.leases.LeaseBusy(name)
        yield None

    async def no_erasure(*args: Any) -> None:
        pass

    world.ASSIGNED_PAGE_SIZE = store.ASSIGNED_PAGE_SIZE
    world.assigned_sources_page = sources_page
    world.latest_source = latest
    monkeypatch.setattr(queue, "write", write)
    monkeypatch.setattr(queue, "pending", pending)
    monkeypatch.setattr(queue, "page", page)
    monkeypatch.setattr(sources, "_retirement_pending", retiring)
    monkeypatch.setattr(sources, "_require_no_erasure", no_erasure)
    monkeypatch.setattr(sources, "_now_iso", lambda: world.now.replace(microsecond=0).isoformat())
    monkeypatch.setattr(cleanup, "utc_now", lambda: world.now)
    monkeypatch.setattr(cleanup.leases, "has_live_holder", live)
    monkeypatch.setattr(cleanup.leases, "cluster_lease", lease)
    monkeypatch.setattr(cleanup.pass_context, "resume_cursor", lambda: seen.cursor)
    monkeypatch.setattr(cleanup.pass_context, "set_cursor", lambda s: setattr(seen, "cursor", s))
    monkeypatch.setattr(
        cleanup.pass_context, "note_failure", lambda e, what: seen.failures.append(str(e))
    )
    monkeypatch.setattr(cleanup, "set_worker_identity", lambda *a, **kw: None)
    monkeypatch.setattr(cleanup.settings, "knowledge_source_worker_copy_max_age_seconds", MAX_AGE)
    return seen


def _verified(world: Any, name: str, ago: float, **detail: Any) -> None:
    """The sync state of a source whose last turn ended ok `ago` seconds ago."""
    stamp = (world.now - timedelta(seconds=ago)).replace(microsecond=0).isoformat()
    state = {
        "status": "ok",
        "verified_at": stamp,
        "turn_ended_at": stamp,
        "last_full_at": stamp,
        "turn_version": world.rows[name].version,
        **detail,
    }
    world.states[name] = {"state_value": "", "detail": json.dumps(state)}


def _pass() -> None:
    asyncio.run(cleanup.run_once())


def test_an_unverified_source_past_the_bound_is_queued_as_expired(
    world: Any, library: Any, parked: Any
) -> None:
    """Fails when a source nobody verified within the bound keeps its copies, when one
    inside the bound loses them, or when a source never verified does not count from its
    creation."""
    src, new = world.assign(), world.assign("fresh-notes")
    for n in range(2):
        library.seed(src.source_id, f"page-{n}")
    library.seed(new.source_id, "page-1")
    _verified(world, "notes", MAX_AGE - 60)
    parked.created["fresh-notes"] = world.now - timedelta(seconds=MAX_AGE - 60)
    _pass()
    # The sentinel: the pass read the registry and both sources were inside the bound.
    assert parked.scans == [("", "", "")]
    assert parked.entries == {} and library.deletes == [] and world.state_writes == 0
    world.tick(120)
    _pass()
    assert {(e.source_id, e.reason, e.home) for e in parked.entries.values()} == {
        (src.source_id, "expired", ops.HOME),
        (new.source_id, "expired", ops.HOME),
    }
    assert library.copies(src.source_id) == [] and library.copies(new.source_id) == []
    retired = [(a["subject"]["source_name"], a["subject"]["documents"]) for a in library.audits]
    assert sorted(retired) == [("fresh-notes", 1), ("notes", 2)]
    assert {a["subject"]["reason"] for a in library.audits} == {"expired"}
    assert parked.failures == []


def test_a_source_with_a_live_turn_is_not_expired(world: Any, library: Any, parked: Any) -> None:
    """Fails when the copies of a source whose turn is running are queued, or when a
    turn lease nobody gave back keeps them past its bound."""
    src = world.assign()
    library.seed(src.source_id, "page-1")
    _verified(world, "notes", MAX_AGE + 60)
    claim = ops._claim().claim
    _pass()
    assert parked.entries == {} and len(library.copies(src.source_id)) == 1
    # The turn ends without an error: the source is verified and keeps its copies.
    ops._done(claim)
    _pass()
    assert parked.entries == {}
    # A worker that claims and stops holds the lease for the turn's bound, no longer.
    world.tick(MAX_AGE + 60)
    assert ops._claim().status == "claimed"
    _pass()
    assert parked.entries == {}
    world.tick(ops.BOUND + 1)
    _pass()
    assert [e.reason for e in parked.entries.values()] == ["expired"]
    assert library.copies(src.source_id) == []


def test_an_expired_source_stays_active_and_its_next_turn_is_full(
    world: Any, library: Any, parked: Any
) -> None:
    """Fails when an expiry rewrites or removes the registration, leaves the last full
    listing in the state so the next turn lists only what changed, or lets a turn start
    while the entry is pending."""
    src = world.assign()
    first = ops._claim()
    assert first.source.full and ops._put(first.claim).status == "stored"
    ops._done(first.claim)
    world.tick(ops.INTERVAL)
    second = ops._claim()
    assert not second.source.full  # the sentinel: a verified source lists what changed
    ops._done(second.claim)
    world.tick(MAX_AGE + 1)
    _pass()
    detail = world.detail()
    assert world.rows["notes"] == src
    assert detail["copies_expired_at"] == world.now.replace(microsecond=0).isoformat()
    assert detail["last_full_at"] == "" and detail["status"] == "ok"
    assert ops._claim().status == "none"
    world.tick(_clear_bound() + 1)
    _pass()
    assert parked.entries == {}
    again = ops._claim()
    assert again.status == "claimed" and again.source.full


def test_an_expired_entry_is_not_blocked_by_its_active_row(
    world: Any, library: Any, parked: Any
) -> None:
    """Fails when an entry queued for the copies' age waits for its row to go inactive,
    as a removal's does: the row never does, and the copies would be served for ever."""
    src = world.assign()
    library.seed(src.source_id, "page-1")
    _verified(world, "notes", MAX_AGE + 60)
    _pass()
    (entry,) = parked.entries.values()
    assert world.rows["notes"].active and entry.assigned
    assert not cleanup._blocks_retirement(entry, world.rows["notes"])
    assert cleanup._blocks_retirement(
        dataclasses.replace(entry, reason="removed"), world.rows["notes"]
    )
    assert library.copies(src.source_id) == []


def test_a_source_parked_past_the_bound_is_retired_and_imports_again(
    world: Any, library: Any, parked: Any
) -> None:
    """Fails when a worker that stopped for longer than the bound leaves its copies
    served, when its copies go inside the bound, when a source past the bound that holds
    no copy is queued, or when its next turn does not import them again."""
    src = world.assign()
    world.assign("paused-notes", paused=True)  # as old as the other, and never imported
    turn = ops._claim()
    for n in (1, 2):
        assert ops._put(turn.claim, ops._upload(f"page-{n}")).status == "stored"
    ops._done(turn.claim)
    world.tick(MAX_AGE - 60)
    _pass()
    assert len(library.copies(src.source_id)) == 2 and parked.entries == {}
    world.tick(120)
    _pass()
    assert library.copies(src.source_id) == []
    assert list(parked.entries) == [src.source_id]
    expired_at = world.now.replace(microsecond=0).isoformat()
    detail = sources._state_detail(world.states["notes"])
    shown = sources._assigned_sync(world.rows["notes"], detail, world.now)
    assert (shown.copies_expired_at, shown.status) == (expired_at, "ok")
    world.tick(_clear_bound() + 1)
    _pass()
    # The entry cleared and both sources are still past the bound with no copy: a pass
    # that queued them again would hold the claim off for another entry's age, each pass.
    writes = world.state_writes
    _pass()
    assert parked.entries == {} and world.state_writes == writes
    assert world.detail("paused-notes") == {}
    turn = ops._claim()
    assert turn.source.full and turn.source.remaining_documents == 2000
    for n in (1, 2):
        assert ops._put(turn.claim, ops._upload(f"page-{n}")).status == "stored"
    ops._done(turn.claim)
    # Verified again: the next pass leaves the copies and the state as they are.
    writes = world.state_writes
    _pass()
    assert len(library.copies(src.source_id)) == 2 and parked.entries == {}
    assert world.state_writes == writes
    assert world.detail()["copies_expired_at"] == expired_at


def test_the_page_cursor_resumes_and_wraps(world: Any, library: Any, parked: Any) -> None:
    """Fails when a pass reads the registry from its start while the last one stopped
    inside it, never returns to the start, or leaves a cursor that a build without the
    scan cannot read as the queue's position."""
    world.ASSIGNED_PAGE_SIZE = 2
    for name in ("aa", "bbb", "cccc"):
        world.assign(name)
        _verified(world, name, 60)
    read: list[str] = []
    states = world.read_states

    async def reading(org: str, namespace: str, names: list[str]) -> Any:
        read.extend(names)
        return await states(org, namespace, names)

    world.read_states = reading
    _pass()
    assert read == ["aa", "bbb"]
    place = [_org_hash(ops.ORG), ops.HOME, "bbb"]
    # Two strings, as the queue's position always was; the scan's follows the org hash.
    key, tail = json.loads(parked.cursor)
    assert (key, json.loads(tail)) == ("", place)
    _pass()
    assert read == ["aa", "bbb", "cccc"] and parked.cursor == json.dumps(["", ""])
    _pass()
    assert read[3:] == ["aa", "bbb"]
    assert parked.scans == [("", "", ""), tuple(place), ("", "", "")]
    # Beside a queue position, and as a build without the scan wrote the cursor.
    at = ("knowledge_source_retire:x", "F" * 64)
    parked.cursor = cleanup._cursor(at, ("A" * 64, "n", "s"))
    assert json.loads(parked.cursor)[1].startswith("F" * 64 + "[")
    assert cleanup._after() == (at, ("A" * 64, "n", "s"))
    parked.cursor = json.dumps(list(at))
    assert cleanup._after() == (at, ("", "", ""))
    # A position the stored cursor has no room for starts the scan over.
    wide = "n" * cleanup.pass_context.MAX_CURSOR
    assert cleanup._cursor(at, ("A" * 64, wide, "s")) == json.dumps(list(at))


def test_a_raised_state_read_queues_nothing(
    world: Any, library: Any, parked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a state or lease read that raises queues an entry: a state that cannot
    be read would count as a missing one, and a page of sources would expire at once."""
    for name in ("aa", "bbb"):
        src = world.assign(name)
        library.seed(src.source_id, "page-1")
        _verified(world, name, MAX_AGE + 60)
    states, calls = world.read_states, 0

    async def unreadable(*args: Any, **kwargs: Any) -> Any:
        raise OSError("the store did not answer")

    async def unreadable_under_the_lease(org: str, namespace: str, names: list[str]) -> Any:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise OSError("the store did not answer")
        return await states(org, namespace, names)

    world.read_states = unreadable
    _pass()
    assert parked.entries == {} and parked.failures == ["SYNC_FAILED"]
    # The scan stays where the read failed.
    assert parked.cursor == json.dumps(["", ""])
    world.read_states = unreadable_under_the_lease
    _pass()
    assert parked.entries == {} and parked.failures == ["SYNC_FAILED"] * 3
    world.read_states = states
    live = cleanup.leases.has_live_holder
    monkeypatch.setattr(cleanup.leases, "has_live_holder", unreadable)
    _pass()
    assert parked.entries == {} and parked.failures == ["SYNC_FAILED"] * 4
    assert library.deletes == [] and world.state_writes == 0
    # The sentinel: with every read answering, both sources are past the bound.
    monkeypatch.setattr(cleanup.leases, "has_live_holder", live)
    _pass()
    assert len(parked.entries) == 2 and world.state_writes == 2


def test_the_pass_reports_what_it_expired_and_why(
    world: Any, library: Any, parked: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the pass does not count the sources it expired by whether their worker
    stopped or a person must act, counts a source inside the bound as expired, misses a
    healthy source nobody verified for a day, queues a pending entry again, or names a
    source in its report."""
    cases = {
        "aa": ("ok", MAX_AGE + 60, False),
        "bbb": ("failed", MAX_AGE + 60, False),
        "cccc": ("needs_reconnect", MAX_AGE + 60, False),
        "ddddd": ("blocked", MAX_AGE + 60, False),
        "eeeeee": ("ok", MAX_AGE + 60, True),
        "fffffff": ("ok", 2 * 86_400, False),
        "gggggggg": ("importing", 2 * 86_400, False),
        "hhhhhhhhh": ("failed", 2 * 86_400, False),
        "iiiiiiiiii": ("ok", 3600, False),
    }
    held = {}
    for name, (status, ago, paused) in cases.items():
        held[name] = world.assign(name, paused=paused)
        library.seed(held[name].source_id, "page-1")
        _verified(world, name, ago, status=status)

    def reported() -> list[str]:
        lines = [r.getMessage() for r in caplog.records if r.name == cleanup.log.name]
        caplog.clear()
        return lines

    with caplog.at_level(logging.INFO, logger=cleanup.log.name):
        _pass()
        line = "knowledge_source_retire: expired_silent=2 expired_waiting=3 silent_over_day=2"
        assert reported() == [line]
        assert not any(name in line for name in (*cases, ops.HOME, ops.ORG))
        assert sorted(e.name for e in parked.entries.values()) == sorted(cases)[:5]
        # A copy that landed after the retirement: the pending entry is not queued again,
        # which would move the age that clears it, and is not counted twice.
        queued = {e.source_id: e.queued_at for e in parked.entries.values()}
        library.seed(held["aa"].source_id, "page-late")
        world.tick(60)
        _pass()
        assert reported() == [line.replace("=2 expired_waiting=3", "=0 expired_waiting=0")]
        assert {e.source_id: e.queued_at for e in parked.entries.values()} == queued
        assert library.copies(held["aa"].source_id) == []


def test_a_paused_source_is_not_counted_silent(world: Any, library: Any, parked: Any) -> None:
    """Fails when the pass counts a paused source inside the bound as silent: nobody
    expects its worker to verify it, and the source list does not mark it either."""
    world.assign("aa", paused=True)
    world.assign("bbb")
    for name in ("aa", "bbb"):
        _verified(world, name, 2 * 86_400)
    with cleanup.pass_context.ensure_pass(cleanup.WORKER) as ctx:
        _pass_in(ctx)
    assert ctx.public_counts == {"expired_silent": 0, "expired_waiting": 0, "silent_over_day": 1}
    shown = {
        name: sources._assigned_sync(
            world.rows[name], sources._state_detail(world.states[name]), world.now
        ).silent
        for name in ("aa", "bbb")
    }
    assert shown == {"aa": False, "bbb": True}


def test_a_failed_pass_declares_what_it_counted(
    world: Any, library: Any, parked: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that raises after its scan declares no counts, or a pass that
    counted nothing declares none: a missing row would read as a pass that never ran."""
    held = world.assign("aa")
    library.seed(held.source_id, "page-1")
    _verified(world, "aa", MAX_AGE + 60)
    world.assign("bbb")
    _verified(world, "bbb", 2 * 86_400)

    async def unreadable(after: Any) -> Any:
        raise OSError("the queue did not answer")

    monkeypatch.setattr(queue, "page", unreadable)
    with cleanup.pass_context.ensure_pass(cleanup.WORKER) as ctx:
        with pytest.raises(OSError):
            _pass_in(ctx)
    assert ctx.public_counts == {"expired_silent": 1, "expired_waiting": 0, "silent_over_day": 1}
    # A pass over no source declares its zeros.
    world.rows.clear()
    with cleanup.pass_context.ensure_pass(cleanup.WORKER) as ctx:
        with pytest.raises(OSError):
            _pass_in(ctx)
    assert ctx.public_counts == {"expired_silent": 0, "expired_waiting": 0, "silent_over_day": 0}


def _scanned(n: int, *, access: str = MIRRORED_ACCESS, paused: bool = False, bound: int = 0) -> Any:
    """A source of the copy age scan's page in namespace `team`."""
    return store.AssignedRow(
        "acme", "team", f"s{n}", str(UUID(int=n)), ops.START, "0" * 64, paused, access, bound
    )


def test_the_scan_counts_the_mirrored_sources_whose_lists_are_past_their_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the copy age scan counts a namespace source, a paused one or one with no
    stale copy, judges a list by another bound than the one its assignment states (the
    deployment's default when it states none), reads anything for a namespace with no
    mirrored source, or stops on a count that fails instead of counting none."""
    now = datetime(2026, 6, 1, tzinfo=UTC)
    rows = [
        _scanned(1, bound=7200),
        _scanned(2),
        _scanned(3, paused=True),
        _scanned(4, access=NAMESPACE_ACCESS),
        _scanned(5),
    ]
    asked: list[dict[str, datetime]] = []
    failures: list[str] = []

    async def live_mirror(org: str, namespace: str) -> str:
        assert (org, namespace) == ("acme", "team")
        return "acl-" + "c" * 24

    async def stale(org: str, mirror: str, cutoffs: dict[str, datetime]) -> dict[str, int]:
        asked.append(cutoffs)
        return {rows[0].source_id: 2, rows[1].source_id: 1, rows[4].source_id: 0}

    monkeypatch.setattr(cleanup, "utc_now", lambda: now)
    monkeypatch.setattr(cleanup.mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(cleanup.store, "count_stale_lists", stale)
    monkeypatch.setattr(cleanup.pass_context, "note_failure", lambda e, what: failures.append(what))
    assert asyncio.run(cleanup._stale_lists("acme", "team", rows)) == 2
    default = now - timedelta(seconds=default_bound_s())
    assert asked == [
        {
            rows[0].source_id: now - timedelta(seconds=7200),
            rows[1].source_id: default,
            rows[4].source_id: default,
        }
    ]
    asked.clear()
    assert asyncio.run(cleanup._stale_lists("acme", "team", rows[2:4])) == 0
    assert asked == []

    async def unread(*_: Any) -> dict[str, int]:
        raise OSError("the count did not answer")

    monkeypatch.setattr(cleanup.store, "count_stale_lists", unread)
    assert asyncio.run(cleanup._stale_lists("acme", "team", rows)) == 0
    assert failures == ["source retirement"]


def test_the_pass_records_its_stale_sources_outside_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pass does not add the stale sources its scan counted to
    `loom.knowledge.access.stale_sources`, or adds them inside its private scope, where
    every public metric is dropped."""
    added: list[int] = []

    async def scan(found: cleanup.Expired) -> None:
        assert not diagnostics.public_diagnostics()
        found.stale_lists = 3

    monkeypatch.setattr(cleanup, "_run_once", scan)
    monkeypatch.setattr(cleanup.metrics, "_access_stale_sources", SimpleNamespace(add=added.append))
    asyncio.run(cleanup.run_once())
    assert added == [3]


def _pass_in(ctx: Any) -> None:
    """One pass inside the pass context `ctx`, which `asyncio.run` copies into its task."""
    assert cleanup.pass_context.current() is ctx
    asyncio.run(cleanup.run_once())


def test_a_source_at_its_cap_keeps_its_copies_past_the_age_bound(
    world: Any, library: Any, parked: Any
) -> None:
    """Fails when a source whose worker ends its turns without an error loses its copies
    because Loom's own document limit refused its new documents: a refusal on Loom's
    side is a count, and only a connection nobody checked ages out."""
    capped = world.assign(max_documents=2)
    idle = world.assign("idle-notes", reader="wiki")  # a reader the worker does not run
    library.seed(idle.source_id, "page-1")
    _verified(world, "idle-notes", 0)
    for day in range(9):
        turn = ops._claim()
        assert turn.source.name == "notes"
        assert turn.source.remaining_documents == (2 if day == 0 else 0)
        if day == 0:
            for n in (1, 2):
                assert ops._put(turn.claim, ops._upload(f"page-{n}")).status == "stored"
        assert ops._put(turn.claim, ops._upload("page-3")).status == "over_cap"
        ops._done(turn.claim, counts={"listed": 3, "over_cap": 1})
        world.tick(86_400)
        _pass()
    assert len(library.copies(capped.source_id)) == 2
    assert "copies_expired_at" not in world.detail("notes")
    # The sentinel: beside it, a source nobody checked for the same nine days expired.
    assert library.copies(idle.source_id) == []
    assert world.detail("idle-notes")["copies_expired_at"]


# -- a removal for good -------------------------------------------------------------------


def _removal_change(
    item: queue.Retirement, *, reason: str = "privacy", now: datetime | None = None
) -> Change:
    """The change a removal wrote, by default the one that queued `item`: at its time."""
    stamped = datetime.fromisoformat(item.queued_at) if item.queued_at else datetime.now(UTC)
    return removal_change(
        item.source_id,
        "pc_9",
        documents=1,
        reason=reason,
        requester="ada@example.com",
        confirmed_by="human:ana@example.com",
        now=now or stamped,
    )


def _queued(seconds_ago: float = 1) -> queue.Retirement:
    """An entry a removal queued `seconds_ago`, as this build stamps every entry."""
    return dataclasses.replace(_item(), queued_at=_ago(seconds_ago))


def test_an_entry_of_a_removal_for_good_removes_its_copies_for_privacy(
    work: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when the copies of a source removed with its documents are retired
    # restorably, or the entry is cleared while a copy is left.
    item = _queued()
    _put(work, item, "address#id")
    work.current[(item.org, item.namespace, item.name)] = dataclasses.replace(
        item.source(), active=False, pending_delete=True
    )
    work.removals[item.source_id] = _removal_change(item)
    calls: list[tuple[str, str, bool]] = []

    async def for_good(
        src: Any, change: Any, *, decided: Decided, assigned: bool, uploaded: bool, run: Any
    ) -> Any:
        assert decided.mechanism == "source_removed" and not uploaded
        calls.append((src.mirror, change.change_id, assigned))
        work.docs[(item.org, item.home, "source-id:" + item.source_id)].clear()
        return cleanup.ForGood(done=True, removed=1)

    monkeypatch.setattr(cleanup, "remove_for_good", for_good)
    asyncio.run(cleanup.run_once())
    assert calls == [(item.home, "pc_9", False)] and work.retired == []
    assert work.cleared == [item.source_id] and work.failures == []


@pytest.mark.parametrize(
    ("active", "after_s", "for_good"),
    [(False, 60, True), (True, 60, False), (False, -60, False)],
)
def test_a_switch_s_entry_takes_a_removal_for_good_written_after_it(
    work: Any, monkeypatch: pytest.MonkeyPatch, active: bool, after_s: int, for_good: bool
) -> None:
    """Fails when the copies a switch of access left at the source's previous home are
    retired restorably once the source was removed for good after the switch: the
    removal's own entry is at the other home, or none was queued for want of a mirror.
    Or when they are removed for good while the source is still active (a removal for
    good that failed before it retired the source), or for a removal before the switch."""
    item = dataclasses.replace(_item(), reason=queue.ACCESS_CHANGED, queued_at=_ago(600))
    _put(work, item, "address#id")
    work.current[(item.org, item.namespace, item.name)] = dataclasses.replace(
        item.source(), active=active, pending_delete=not active
    )
    switched_at = datetime.fromisoformat(item.queued_at)
    work.removals[item.source_id] = _removal_change(
        item, now=switched_at + timedelta(seconds=after_s)
    )
    calls: list[str] = []

    async def removed_for_good(
        src: Any, change: Any, *, decided: Decided, assigned: bool, uploaded: bool, run: Any
    ) -> Any:
        assert decided.mechanism == "source_removed"
        calls.append(change.change_id)
        work.docs[(item.org, item.home, "source-id:" + item.source_id)].clear()
        return cleanup.ForGood(done=True, removed=1)

    monkeypatch.setattr(cleanup, "remove_for_good", removed_for_good)
    asyncio.run(cleanup.run_once())
    if for_good:
        assert calls == ["pc_9"] and work.retired == []
    else:
        assert calls == [] and [uri for _, uri in work.retired] == ["address#id"]
    assert work.cleared == [item.source_id] and work.failures == []


def test_an_unread_removal_retires_nothing_and_keeps_the_entry(
    work: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a removal whose change cannot be read falls back to a restorable
    # retirement: the request may have been for good.
    item = _queued()
    _put(work, item, "address#id")

    async def unread(src: Any) -> Any:
        raise RuntimeError("the changes table did not answer")

    monkeypatch.setattr(cleanup, "removal_change_of", unread)
    asyncio.run(cleanup.run_once())
    assert work.retired == [] and work.cleared == [] and work.failures


@pytest.mark.parametrize("queued_at", ["stale", "same_second", "none"])
def test_a_change_the_entry_s_removal_did_not_write_keeps_its_copies_restorable(
    work: Any, monkeypatch: pytest.MonkeyPatch, queued_at: str
) -> None:
    # Fails when a change left by an earlier request for good that failed before it
    # retired the source turns a later removal that keeps the copies restorable into a
    # removal for good: one minutes older than the entry, or one of the same second as
    # an entry stamped to the second (a namespace's retirement queues those). Or when an
    # entry a build before the change queued (no time) reads one.
    second = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    item = {
        "stale": _queued(1),
        "same_second": dataclasses.replace(_item(), queued_at=second.isoformat()),
        "none": _item(),
    }[queued_at]
    _put(work, item, "address#id")
    work.current[(item.org, item.namespace, item.name)] = dataclasses.replace(
        item.source(), active=False, pending_delete=True
    )
    earlier = (
        second + timedelta(milliseconds=300)
        if queued_at == "same_second"
        else datetime.now(UTC) - timedelta(minutes=5)
    )
    work.removals[item.source_id] = _removal_change(item, now=earlier)

    async def for_good(*_: Any, **__: Any) -> Any:
        raise AssertionError("removed for good")

    monkeypatch.setattr(cleanup, "remove_for_good", for_good)
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["address#id"]
    assert work.cleared == [item.source_id] and work.failures == []


def test_a_removal_for_good_pages_the_copies_and_leaves_the_held_ones_to_the_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a copy deferred under the change is removed again, a page is skipped, a
    # page past the pass's time budget or document bound is read, or a removal is counted
    # without its reason or against no bound.
    src = KnowledgeSource(
        org="acme",
        namespace="team",
        name="decks",
        kind="gdrive",
        source_id=str(UUID(int=1)),
        access=MIRRORED_ACCESS,
        mirror="acl-" + "a" * 24,
    )
    change = _removal_change(_item(), reason="legal")
    decided = Decided("source_removed")
    copies = [f"https://x/{n:04}#{src.source_id}" for n in range(1500)]
    removed: list[list[str]] = []
    counted: list[dict[str, Any]] = []
    pages: list[tuple[str, str, str]] = []

    async def held_set(org: str, namespace: str) -> HeldSet:
        assert namespace == src.mirror
        return HeldSet({}, {copies[3]: (5,)})

    async def deferred(org: str, namespace: str, **kw: Any) -> list[Any]:
        assert (kw["state"], kw["cause"], kw["change_id"]) == ("deferred", "source_removed", "pc_9")
        return [SimpleNamespace(source_uri=copies[0], address_sha256="0", removal_id="x")]

    async def addresses(org: str, namespace: str, tag: str, *, after: str, page: int) -> list[str]:
        pages.append((namespace, tag, after))
        return [u for u in copies if u > after][:page]

    async def privacy_remove(org: str, namespace: str, uris: list[str], **kw: Any) -> Any:
        assert (kw["cause"], kw["change_id"], namespace) == ("source_removed", "pc_9", src.mirror)
        assert kw["decided"] == decided
        removed.append(list(uris))
        held = [u for u in uris if kw["held"].covers([], u)]
        return SimpleNamespace(removed=[u for u in uris if u not in held], deferred=held)

    async def none_deleted(*_: Any, **__: Any) -> list[tuple[str, str]]:
        return []

    monkeypatch.setattr(cleanup.legal_holds, "held_set", held_set)
    monkeypatch.setattr(cleanup.document_removals, "removals_where", deferred)
    monkeypatch.setattr(cleanup.gov_store, "stored_addresses", addresses)
    monkeypatch.setattr(cleanup.store, "deleted_copies", none_deleted)
    monkeypatch.setattr(cleanup.document_removals, "privacy_remove", privacy_remove)
    monkeypatch.setattr(
        cleanup.metrics, "record_governance_removals", lambda **kw: counted.append(kw)
    )
    # A request: pages of the removal call's bound until the copies end.
    out = asyncio.run(cleanup.remove_for_good(src, change, decided=decided))
    assert (out.done, out.removed, out.held) == (True, 1498, 2)
    assert [len(p) for p in removed] == [999, 500] and copies[0] not in removed[0]
    assert pages[0] == (src.mirror, "source-id:" + src.source_id, "")
    assert {c["reason"] for c in counted} == {"legal"} and sum(
        c["removed"] for c in counted
    ) == 1498

    def pass_of(left: int, seconds: float = 600.0) -> source_sync.Pass:
        now = time.monotonic()
        return source_sync.Pass(budget=source_sync.PassBudget(now, now + seconds), left=left)

    # A worker pass: no page reads past what the pass may still remove, each removed copy
    # lowers its bound, and the leg stops once the bound is reached.
    removed.clear()
    run = pass_of(700)
    out = asyncio.run(cleanup.remove_for_good(src, change, decided=decided, run=run))
    assert (out.done, out.removed, run.left) == (False, 700, 0)
    assert [len(p) for p in removed] == [699, 2]  # 700 read: one deferred before, one held
    # A pass whose time is spent reads no page.
    pages.clear()
    out = asyncio.run(
        cleanup.remove_for_good(src, change, decided=decided, run=pass_of(5000, seconds=0))
    )
    assert not out.done and pages == []


def test_a_removal_for_good_records_the_copies_an_earlier_removal_left_restorable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a copy an earlier plain removal, an exclusion or the sync deleted
    restorably stays restorable after its source is removed for good, or one a privacy
    record already covers is recorded again."""
    item = _item(home="team")
    src = item.source()
    change = _removal_change(item)
    prefix = assigned_prefix(src.source_id)
    old, purged, held = (f"{prefix}{n}" for n in ("old", "purged", "held"))
    removed: list[list[str]] = []
    asked: list[dict[str, Any]] = []

    async def no_holds(org: str, namespace: str) -> HeldSet:
        return HeldSet({}, {})

    async def deferred(org: str, namespace: str, **kw: Any) -> list[Any]:
        return [SimpleNamespace(source_uri=held, address_sha256="0", removal_id="x")]

    async def no_live(*_: Any) -> list[str]:
        return []

    async def deleted(org: str, namespace: str, **kw: Any) -> list[tuple[str, str]]:
        asked.append(kw)
        return [(old, "d-old"), (purged, "d-purged"), (held, "d-held")][: kw["limit"]]

    async def records(org: str, namespace: str, uris: list[str]) -> dict[str, list[Any]]:
        return {purged: [SimpleNamespace(kind="privacy", state="removed", doc_id="d-purged")]}

    async def privacy_remove(org: str, namespace: str, uris: list[str], **kw: Any) -> Any:
        assert (kw["cause"], kw["change_id"], namespace) == (
            "source_removed",
            "pc_9",
            src.namespace,
        )
        removed.append(list(uris))
        return SimpleNamespace(removed=list(uris), deferred=[])

    async def no_mirror(org: str, namespace: str) -> str:
        return ""

    monkeypatch.setattr(cleanup.legal_holds, "held_set", no_holds)
    monkeypatch.setattr(cleanup.document_removals, "removals_where", deferred)
    monkeypatch.setattr(cleanup.store, "assigned_copies", no_live)
    monkeypatch.setattr(cleanup.store, "deleted_copies", deleted)
    monkeypatch.setattr(cleanup.document_removals, "removed_records_of", records)
    monkeypatch.setattr(cleanup.document_removals, "privacy_remove", privacy_remove)
    monkeypatch.setattr(cleanup.metrics, "record_governance_removals", lambda **kw: None)
    monkeypatch.setattr(cleanup.mirrors, "live_mirror", no_mirror)
    decided = Decided("source_removed")
    out = asyncio.run(cleanup.remove_for_good(src, change, decided=decided, assigned=True))
    assert (out.done, out.removed, out.held) == (True, 1, 0)
    assert removed == [[old]]  # the purged one is covered, the held one waits on its hold
    [kw] = asked
    assert (kw["prefix"], kw["tag"]) == (prefix, "")
    assert datetime.now(UTC) - kw["since"] > cleanup.RESTORE_WINDOW - timedelta(minutes=1)


@pytest.mark.parametrize("access", [NAMESPACE_ACCESS, MIRRORED_ACCESS])
def test_a_removal_for_good_of_an_assigned_source_purges_both_of_its_homes(
    monkeypatch: pytest.MonkeyPatch, access: str
) -> None:
    """Fails when a removal with the documents of a source assigned to a worker subject
    leaves, at the home a switch of its access moved it from, a live copy or one the
    switch's retirement deleted restorably: the mirror's after a widening, the
    namespace's after a narrowing. Each home is read in the source's own key range."""
    mirror = "acl-" + "b" * 24
    source_id = str(UUID(int=3))
    prefix = assigned_prefix(source_id)
    src = KnowledgeSource(
        org="acme", namespace="team", name="notes", kind="mcp", source_id=source_id, access=access
    )
    homes = ("team", mirror)
    live = {ns: f"{prefix}{ns}-live" for ns in homes}
    gone = {ns: f"{prefix}{ns}-gone" for ns in homes}
    removed: dict[str, list[str]] = {}

    async def no_holds(org: str, namespace: str) -> HeldSet:
        return HeldSet({}, {})

    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    async def live_mirror(org: str, namespace: str) -> str:
        assert namespace == "team"
        return mirror

    async def assigned_copies(org: str, namespace: str, sid: str, after: str, n: int) -> list[str]:
        assert sid == source_id
        return [uri for uri in [live[namespace]] if uri > after][:n]

    async def tagged(*_: Any, **__: Any) -> list[str]:
        raise AssertionError("an assigned source's copies read by a tag")

    async def deleted(org: str, namespace: str, **kw: Any) -> list[tuple[str, str]]:
        assert (kw["tag"], kw["prefix"]) == ("", prefix)
        return [(gone[namespace], f"d-{namespace}")][: kw["limit"]] if not kw["after"] else []

    async def no_records(*_: Any) -> dict[str, list[Any]]:
        return {}

    async def privacy_remove(org: str, namespace: str, uris: list[str], **kw: Any) -> Any:
        removed.setdefault(namespace, []).extend(uris)
        return SimpleNamespace(removed=list(uris), deferred=[])

    monkeypatch.setattr(cleanup.legal_holds, "held_set", no_holds)
    monkeypatch.setattr(cleanup.document_removals, "removals_where", nothing)
    monkeypatch.setattr(cleanup.mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(cleanup.store, "assigned_copies", assigned_copies)
    monkeypatch.setattr(cleanup.gov_store, "stored_addresses", tagged)
    monkeypatch.setattr(cleanup.store, "deleted_copies", deleted)
    monkeypatch.setattr(cleanup.document_removals, "removed_records_of", no_records)
    monkeypatch.setattr(cleanup.document_removals, "privacy_remove", privacy_remove)
    monkeypatch.setattr(cleanup.metrics, "record_governance_removals", lambda **kw: None)
    out = asyncio.run(
        cleanup.remove_for_good(
            src,
            _removal_change(_item(home="team")),
            decided=Decided("source_removed"),
            assigned=access == NAMESPACE_ACCESS,
            uploaded=True,
        )
    )
    assert (out.done, out.removed) == (True, 4)
    assert removed == {ns: [live[ns], gone[ns]] for ns in homes}


@pytest.mark.parametrize("registered", [timedelta(hours=1), timedelta(days=400)])
def test_a_removal_for_good_records_no_copy_an_earlier_source_of_its_name_deleted(
    monkeypatch: pytest.MonkeyPatch, registered: timedelta
) -> None:
    """Fails when a namespace source added again under a reused name records the copies
    an earlier source of the name, removed inside the restore window, deleted restorably:
    both carry the name's tag, and nobody asked to purge the earlier source's."""
    now = datetime.now(UTC)
    src = KnowledgeSource(
        org="acme",
        namespace="team",
        name="decks",
        kind="gdrive",
        source_id=str(UUID(int=2)),
        created_at=now - registered,
    )
    asked: list[dict[str, Any]] = []

    async def no_holds(org: str, namespace: str) -> HeldSet:
        return HeldSet({}, {})

    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    async def deleted(org: str, namespace: str, **kw: Any) -> list[tuple[str, str]]:
        asked.append(kw)
        return []

    async def no_records(*_: Any) -> dict[str, list[Any]]:
        return {}

    monkeypatch.setattr(cleanup.legal_holds, "held_set", no_holds)
    monkeypatch.setattr(cleanup.document_removals, "removals_where", nothing)
    monkeypatch.setattr(cleanup.gov_store, "stored_addresses", nothing)
    monkeypatch.setattr(cleanup.store, "deleted_copies", deleted)
    monkeypatch.setattr(cleanup.document_removals, "removed_records_of", no_records)
    decided = Decided("source_removed")
    assert asyncio.run(cleanup.remove_for_good(src, _removal_change(_item()), decided=decided)).done
    [kw] = asked
    assert (kw["tag"], kw["prefix"]) == ("source:decks", "")
    if registered < cleanup.RESTORE_WINDOW:
        assert kw["since"] == src.created_at  # the earlier source's deletions come before
    else:
        assert abs(kw["since"] - (now - cleanup.RESTORE_WINDOW)) < timedelta(minutes=1)


def test_a_released_deferral_of_a_removed_source_is_removed() -> None:
    from server.knowledge.app import hold_release

    record = SimpleNamespace(removal_id="r1")
    evaluator = hold_release._EVALUATORS[("*", "source_removed")]
    assert asyncio.run(evaluator(None, [record])) == {"r1": "remove"}
