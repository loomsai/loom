"""A document source assigned to a worker subject, against a real ClickHouse and a
running server: the registry row with every column, the op from the first call to
what a reader of the namespace is shown, and the removal that retires its copies."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import (
    past_rate_limit,
    past_rate_limit_sync,
    seed_namespaces,
    unique_org,
)
from tests.integration._sources import seed_source

WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "host-control"
DIGEST = "ab" * 32


def _row(org: str, source_id: str = "11111111-2222-4333-8444-555555555555") -> Any:
    from server.knowledge.domain.assigned_source import (
        AssignedItem,
        AssignedSourceConfig,
        encode_assigned_source,
    )
    from server.knowledge.domain.sources import NAMESPACE_ACCESS

    return encode_assigned_source(
        org=org,
        namespace=HOME,
        name="notes",
        source_id=source_id,
        worker_subject=WORKER,
        registrant=HOST,
        access=NAMESPACE_ACCESS,
        config=AssignedSourceConfig(
            version=1,
            reader="pages",
            ref="notes-1",
            generation=7,
            profile_digest=DIGEST,
            selection="selected",
            changed_since=True,
            max_documents=40,
            paused=True,
        ),
        items=(AssignedItem(id="page-1"), AssignedItem(id="page/2 ü")),
    )


@pytest.mark.asyncio
async def test_an_assigned_row_reads_back_with_every_column(worker_source_org: Any) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.self_signup import provision_account
    from server.core.ch import get_client, own_write_reads
    from server.knowledge.domain import sources as domain
    from server.knowledge.domain.assigned_source import decode_assigned_source
    from server.knowledge.store import sources

    ch = get_client()
    org = worker_source_org(unique_org("assigned-source"))
    row = _row(org)
    try:
        await ch.connect()
        await sources.insert_assigned_source(row)
        got = await sources.get_source(org, HOME, "notes")
        assert got is not None
        # Every field the registry stores, as written; the stamps and the row's version
        # are the store's.
        assert got.version > 0
        for field in dataclasses.fields(domain.KnowledgeSource):
            if field.name not in ("created_at", "updated_at", "version"):
                assert getattr(got, field.name) == getattr(row, field.name), field.name
        assert got.created_at is not None and got.updated_at is not None
        assert domain.is_assigned(got)
        assert decode_assigned_source(got) == decode_assigned_source(row)
        assert await sources.list_sources(org, HOME) == [got]
        assert await sources.latest_source(org, HOME, "notes") == got
        assert await sources.holds_assigned(org, HOME)
        assert not await sources.holds_assigned(org, "fleet-other")
        # It has no owner, so it counts against the namespace and against no person.
        assert await sources.active_count(org, HOME) == 1
        assert await sources.active_count(org, HOME, connected=True) == 0

        # A retired row keeps the subject and is no longer held.
        await sources.insert_source(dataclasses.replace(got, active=False))
        gone = await sources.latest_source(org, HOME, "notes")
        assert gone is not None and not gone.active and gone.worker_subject == WORKER
        assert gone.created_at == got.created_at
        assert not await sources.holds_assigned(org, HOME)

        # The agent's home is what its first exchange makes: the directory row its trust
        # tags and the agent's own admin grant. That grant is no share; a share is a
        # live grant the agent made to another subject.
        assert not await sources.is_agent_home(org, HOME, tag="machine:fleet", agent=WORKER)
        await provision_account(
            org=org, namespace=HOME, subject=WORKER, contact_email="", tags=["machine:fleet"]
        )
        assert await sources.is_agent_home(org, HOME, tag="machine:fleet", agent=WORKER)
        assert not await sources.is_agent_home(org, HOME, tag="machine:other", agent=WORKER)
        assert not await sources.is_agent_home(
            org, HOME, tag="machine:fleet", agent="sa:fleet:other"
        )
        with own_write_reads():
            owner = await ch.query_all(
                "SELECT subject, role, granted_by FROM loom.namespace_grants FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String}",
                params={"org": org, "ns": HOME},
            )
        assert [(g["subject"], g["role"], g["granted_by"]) for g in owner] == [
            (WORKER, "admin", WORKER)
        ]
        assert not await sources.lent_by(org, HOME, WORKER)
        await ch.insert(
            "loom.namespace_grants",
            [
                {
                    "org": org,
                    "namespace": HOME,
                    "subject": "sa:fleet:mate",
                    "role": "viewer",
                    "granted_by": WORKER,
                    "version": 1,
                }
            ],
        )
        assert await sources.lent_by(org, HOME, WORKER)
        assert not await sources.lent_by(org, HOME, "sa:some-admin")
    finally:
        await ch.disconnect()


@pytest.mark.asyncio
async def test_no_restore_check_counts_an_assignment(worker_source_org: Any) -> None:
    """An assignment names no owner, so no owner's deletion can have removed it: the
    inventory a restore verifies leaves out its active row and its retired one, and the
    registrations the restore would remove for an account name none of them."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client, sequential_reads
    from server.knowledge.store import sources

    ch = get_client()
    org = worker_source_org(unique_org("assigned-restore"))
    row = _row(org)

    async def raw() -> list[Any]:
        with sequential_reads():
            return await ch.query_all(
                "SELECT * FROM loom.knowledge_sources WHERE org = {org:String} ORDER BY version",
                params={"org": org},
            )

    try:
        await ch.connect()
        await sources.insert_assigned_source(row)
        await sources.insert_source(dataclasses.replace(row, active=False))
        stored = await raw()
        # A merge may already have folded the two versions, keeping the newest.
        assert [r["active"] for r in stored] in ([True, False], [False])
        assert org not in {named for named, _, _ in await sources.worker_restore_inventory()}
        assert await sources.worker_account_sources(org, [row.connection_id]) == []
        # Nothing written: a merge may fold the two versions since, and keeps the newest.
        assert await raw() in (stored, stored[-1:])
    finally:
        await ch.disconnect()


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


def test_an_administrator_assigns_a_source_and_a_reader_is_shown_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    org = worker_source_org(unique_org("assigned-op"))
    # The agent's home as its first exchange leaves it (`provision_account`): the
    # directory row and the agent's own admin grant.
    seed_namespaces(
        ch_client,
        [{"org": org, "namespace": HOME, "owner_email": WORKER, "tags": ["machine:fleet"]}],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    body = {
        "org": org,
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
    op = "knowledge.source.worker_assign"

    # The worker subject itself is refused, and a namespace that is not its home.
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=WORKER)
    refused = _post(control_plane_url, worker, op, body)
    assert refused.status_code == 403, refused.text[:300]
    assert refused.json()["detail"]["code"] == "SOURCE_WORKER_SELF_ASSIGNED"
    elsewhere = mint_test_token(org=org, namespaces=["team-docs"], roles=["admin"], subject=HOST)
    refused = _post(control_plane_url, elsewhere, op, {**body, "namespace": "team-docs"})
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["code"] == "SOURCE_WORKER_NAMESPACE"
    # A writer of the namespace does not pass the op's role.
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    assert _post(control_plane_url, writer, op, body).status_code == 403

    made = _post(control_plane_url, host, op, body)
    assert made.status_code == 200, made.text[:300]
    first = made.json()
    assert (first["name"], first["created"], first["changed"]) == ("notes", True, True)
    again = _post(control_plane_url, host, op, body).json()
    assert (again["source_id"], again["created"], again["changed"]) == (
        first["source_id"],
        False,
        False,
    )
    changed = _post(control_plane_url, host, op, {**body, "generation": 2, "paused": True}).json()
    assert (changed["source_id"], changed["created"], changed["changed"]) == (
        first["source_id"],
        False,
        True,
    )
    moved = _post(control_plane_url, host, op, {**body, "ref": "notes-2"})
    assert moved.status_code == 409 and moved.json()["detail"]["code"] == "SOURCE_REPLACED"
    other = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="other-admin")
    managed = _post(control_plane_url, other, op, {**body, "generation": 3})
    assert managed.status_code == 403
    assert managed.json()["detail"]["code"] == "SOURCE_MANAGED_BY_REGISTRANT"

    # A reader of the namespace is shown the source; no entry carries a credential.
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME}
    listed = _post(control_plane_url, viewer, "knowledge.source.list", at)
    assert listed.status_code == 200, listed.text[:300]
    inspected = _post(
        control_plane_url, viewer, "knowledge.source.inspect", {**at, "name": "notes"}
    )
    assert inspected.status_code == 200, inspected.text[:300]
    for shown in (listed.json()["sources"][0], inspected.json()):
        assert (shown["kind"], shown["credential_mode"], shown["access"]) == (
            "mcp",
            "worker",
            "namespace",
        )
        assert shown["items"] == [{"id": "page-1"}, {"id": "page-2"}]
        assert (shown["worker_subject"], shown["reader"], shown["managed_by"]) == (
            WORKER,
            "pages",
            HOST,
        )
        rule = shown["access_rule"]
        assert (rule["reader_policy"], rule["stores_copy"], rule["later_matches"]) == (
            "collection_wide",
            True,
            False,
        )

    # The ops made for a native source refuse it and leave it as it is.
    named = {**at, "name": "notes"}
    for native, extra in (
        ("knowledge.source.check", {}),
        ("knowledge.source.update", {"add_items": [{"type": "page", "id": "a" * 32}]}),
    ):
        answer = _post(control_plane_url, host, native, {**named, **extra})
        assert answer.status_code == 422, f"{native}: {answer.text[:300]}"
        assert answer.json()["detail"]["code"] == "SOURCE_WORKER_OWNED", native
    after = _post(control_plane_url, viewer, "knowledge.source.inspect", named).json()
    assert after["items"] == [{"id": "page-1"}, {"id": "page-2"}]


def test_a_namespace_claimed_at_sign_up_is_refused_as_a_persons_own_place(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the mark an agent's claim leaves, which starts as a trust's tag does
    and names no trust, makes the namespace read as an agent's own: the refusal would
    send the administrator to an agent's subject, and no agent's subject is accepted
    there."""
    from server.auth.claim_codes import CLAIMED_TAG

    org = worker_source_org(unique_org("assigned-claimed"))
    claimed = "agent-quill"
    # An agent's home as its trust leaves it, and a namespace as agent sign-up and its
    # claim leave it: its own owner, carrying the claim's mark.
    seed_namespaces(
        ch_client,
        [
            {"org": org, "namespace": HOME, "owner_email": WORKER, "tags": ["machine:fleet"]},
            {"org": org, "namespace": claimed, "owner_email": claimed, "tags": [CLAIMED_TAG]},
        ],
    )
    host = mint_test_token(org=org, namespaces=[HOME, claimed], roles=["admin"], subject=HOST)
    body = {
        "org": org,
        "name": "guide",
        "worker_subject": "sa:docs-sync",
        "reader": "pages",
        "ref": "docs-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "listed",
        "items": [{"id": "space-1"}],
    }
    for namespace, code in ((HOME, "SOURCE_WORKER_NAMESPACE"), (claimed, "PERSONAL_NAMESPACE")):
        refused = _post(
            control_plane_url,
            host,
            "knowledge.source.worker_assign",
            {**body, "namespace": namespace},
        )
        assert refused.status_code == 422, refused.text[:300]
        assert refused.json()["detail"]["code"] == code, namespace


def _agent_home(ch_client: Any, org: str) -> None:
    """The agent's home as its first exchange leaves it: the directory row and the
    agent's own admin grant."""
    seed_namespaces(
        ch_client,
        [{"org": org, "namespace": HOME, "owner_email": WORKER, "tags": ["machine:fleet"]}],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )


def _assignment(org: str) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "worker_subject": WORKER,
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": "page-0"}, {"id": "page-1"}, {"id": "page-2"}],
    }


def _aged(entry: Any) -> Any:
    """`entry` as queued long enough ago that no upload sent before it can still land."""
    from server.knowledge.app import source_retirements as cleanup
    from server.settings import settings

    bound = settings.knowledge_source_sync_max_pass_seconds + cleanup.CLEAR_MARGIN_SECONDS
    queued = datetime.now(UTC) - timedelta(seconds=bound + 60)
    return dataclasses.replace(entry, queued_at=queued.replace(microsecond=0).isoformat())


@contextlib.contextmanager
def _scan_from(entry: Any) -> Any:
    """A pass of the retirement worker over `entry` alone. The queue is shared with every
    other test's entries: a pass that took another test's entry would hold that source's
    turn lease, and the pass of that test would skip its own entry as busy."""
    from unittest import mock

    from server.knowledge.app import source_retirements as cleanup
    from server.workers import pass_context

    page = cleanup.queue.page

    async def own(after: Any) -> list[dict[str, Any]]:
        return [row for row in await page(after) if row["state_key"] == entry.key]

    with (
        pass_context.ensure_pass(cleanup.WORKER) as ctx,
        mock.patch.object(cleanup.queue, "page", own),
    ):
        ctx.resume_cursor = json.dumps([entry.key, ""])
        yield


@pytest.mark.asyncio
async def test_removal_leaves_no_live_copy_and_no_hit(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    from server.core import pg
    from server.core.ch import get_client
    from server.core.pg_lease import PublicationPending
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app import source_retirements as cleanup
    from server.knowledge.app import writes
    from server.knowledge.domain.assigned_source import assigned_uri
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import source_retirements as queue
    from server.memory.domain.provenance import pipeline_actor

    org = worker_source_org(unique_org("assigned-removal"))
    _agent_home(ch_client, org)
    at = {"org": org, "namespace": HOME}
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    reader = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    op = "knowledge.source.worker_assign"
    made = _post(control_plane_url, host, op, _assignment(org))
    assert made.status_code == 200, made.text[:300]
    source_id = made.json()["source_id"]
    copies = [assigned_uri(source_id, f"page-{n}") for n in range(3)]
    members_own = assigned_uri(source_id, "members-own")

    def hits() -> set[str]:
        query = {**at, "query": "zeppelin mooring checklist", "top_k": 10}
        found = _post(control_plane_url, reader, "knowledge.search", query)
        assert found.status_code == 200, found.text[:300]
        return {hit["source_uri"] for hit in found.json()["results"]}

    def held(uri: str) -> bool:
        got = _post(control_plane_url, reader, "knowledge.get", {**at, "source_uri": uri})
        assert got.status_code == 200, got.text[:300]
        return bool(got.json()["found"])

    ch = get_client()
    try:
        await ch.connect()
        # Three copies as a sync turn writes them, and a member's own document at an
        # address of the same form.
        with pipeline_actor(SYNC_WORKER_ACTOR):
            for n, uri in enumerate(copies):
                text = f"Zeppelin mooring checklist, part {n}. " + "Check the mast. " * 6
                with contextlib.suppress(PublicationPending):
                    await writes.handle_knowledge_upsert(
                        KnowledgeUpsertInput(
                            org=org,
                            namespace=HOME,
                            source_uri=uri,
                            content=text,
                            title=f"Mooring {n}",
                            tags=["source:notes"],
                            source_class="imported",
                        )
                    )
        mine = {"source_uri": members_own, "content": "A zeppelin mooring checklist of my own."}
        added = _post(control_plane_url, writer, "knowledge.add", {**at, **mine})
        assert added.status_code == 200, added.text[:300]
        assert set(copies) <= hits() and all(held(uri) for uri in copies)

        # A namespace administrator who did not assign the source is refused.
        remove = {**at, "name": "notes", "confirm": "notes"}
        other = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="other")
        refused = _post(control_plane_url, other, "knowledge.source.remove", remove)
        assert refused.status_code == 403, refused.text[:300]
        assert refused.json()["detail"]["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
        assert set(copies) <= hits()

        removed = _post(control_plane_url, host, "knowledge.source.remove", remove)
        assert removed.status_code == 200, removed.text[:300]
        assert removed.json() == {
            "name": "notes",
            "documents_pending": 0,
            "documents_on_hold": 0,
            "copies": "retiring",
            "documents_withheld": False,
            "change_id": "",
        }
        # No read answers a copy once the call returned; the member's document stays.
        assert not set(copies) & hits() and not any(held(uri) for uri in copies)
        assert held(members_own) and members_own in hits()
        listed = _post(control_plane_url, reader, "knowledge.source.list", at)
        assert listed.json()["sources"] == []

        # The name is taken while the entry waits for an upload still in flight.
        entry = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME)
        again = _post(control_plane_url, host, op, _assignment(org))
        assert again.status_code == 409, again.text[:300]
        assert again.json()["detail"]["code"] == "SOURCE_RETIRING"
        with _scan_from(entry):
            await cleanup.run_once()
        assert await queue.pending(entry)
        # Past its age the worker clears it, and the name takes a new registration.
        await queue.write(_aged(entry), pending=True)
        with _scan_from(entry):
            await cleanup.run_once()
        assert not await queue.pending(entry)
        again = _post(control_plane_url, host, op, _assignment(org))
        assert again.status_code == 200, again.text[:300]
        assert again.json()["created"] is True and again.json()["source_id"] != source_id
        assert not any(held(uri) for uri in copies) and held(members_own)
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.mark.asyncio
async def test_the_queue_scan_reads_a_namespace_home_entry() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import pg
    from server.core.ch import get_client
    from server.core.naming import new_mirror_name
    from server.knowledge.store import source_retirements as queue

    ch = get_client()
    org, source_id = unique_org("assigned-queue"), str(uuid.uuid4())
    queued_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    assigned = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME, queued_at=queued_at)
    mirrored = queue.Retirement(org, "team", "decks", source_id, "gdrive", new_mirror_name())
    try:
        await ch.connect()
        for item in (assigned, mirrored):
            await queue.write(item, pending=True)
        # One id under two homes of one org: the scan answers both, each from its row.
        found = [
            queue.from_row(row)
            for row in await queue.page((assigned.key[:-1], ""))
            if row["org"] == org
        ]
        assert sorted(found, key=lambda item: item.home) == sorted(
            (assigned, mirrored), key=lambda item: item.home
        )
        assert await queue.pending(assigned) and await queue.pending(mirrored)
        await queue.write(assigned, pending=False)
        assert not await queue.pending(assigned) and await queue.pending(mirrored)
        left = [row for row in await queue.page((assigned.key[:-1], "")) if row["org"] == org]
        assert [queue.from_row(row) for row in left] == [mirrored]
        await queue.write(mirrored, pending=False)
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.mark.recovery
@pytest.mark.asyncio
async def test_two_passes_retire_each_copy_once(worker_source_org: Any) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.core import leases, pg
    from server.core.ch import get_client, own_write_reads
    from server.knowledge.api.models_sources import KnowledgeSourceRemoveInput
    from server.knowledge.app import sources as source_ops
    from server.knowledge.domain.assigned_source import assigned_uri
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, turn_lease_name
    from server.knowledge.store import source_retirements as queue
    from server.knowledge.store import sources
    from server.knowledge.workers import source_retirements as worker
    from server.operations.base import Role

    ch = get_client()
    org = worker_source_org(unique_org("assigned-passes"))
    # An id that sorts at the head of the queue, which other tests' entries share.
    source_id = "00000000-0000-4000-8000-" + uuid.uuid4().hex[:12]
    copies = [assigned_uri(source_id, f"page-{n}") for n in range(200)]
    host = AuthInfo(
        subject=HOST, org=org, namespaces=(HOME,), roles=(Role.ADMIN,), is_service_account=True
    )
    try:
        await ch.connect()
        await sources.insert_assigned_source(_row(org, source_id))
        await ch.insert(
            "loom.documents",
            [
                {
                    "org": org,
                    "namespace": HOME,
                    "source_uri": uri,
                    "content": "A copy.",
                    "actor": SYNC_WORKER_ACTOR,
                    "tags": ["source:notes"],
                }
                for uri in copies
            ],
        )
        # A sync turn holds the source while it is removed, so the call retires nothing.
        token = current_auth_var.set(host)
        try:
            async with leases.cluster_lease(turn_lease_name(org, HOME, "notes"), ttl_s=120.0):
                out = await source_ops.handle_knowledge_source_remove(
                    KnowledgeSourceRemoveInput(
                        org=org, namespace=HOME, name="notes", confirm="notes"
                    )
                )
        finally:
            current_auth_var.reset(token)
        assert out.documents_pending == 200
        entry = queue.Retirement(org, HOME, "notes", source_id, "mcp", HOME)
        await queue.write(_aged(entry), pending=True)

        with _scan_from(entry):
            await asyncio.gather(worker.run_pass(), worker.run_pass())
        with own_write_reads():
            assert await sources.count_assigned_copies(org, HOME, source_id) == 0
            assert not await queue.pending(entry)
            # One audit row a page, and the pages together name each copy once.
            audited = await ch.query_one(
                "SELECT sum(JSONExtractUInt(subject, 'documents')) AS n FROM loom.audit_log "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND event_type = 'knowledge.delete' "
                "AND JSONExtractString(subject, 'source_id') = {id:String}",
                {"org": org, "ns": HOME, "id": source_id},
            )
            tombstones = await ch.query_one(
                "SELECT count() AS n, uniqExact(source_uri) AS uris FROM loom.documents "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND superseded_at IS NOT NULL",
                {"org": org, "ns": HOME},
            )
        assert audited is not None and int(audited["n"]) == 200
        assert tombstones is not None
        assert (int(tombstones["n"]), int(tombstones["uris"])) == (200, 200)
        gone = await sources.latest_source(org, HOME, "notes")
        assert gone is not None and not gone.active and not gone.pending_delete
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.mark.recovery
def test_an_erasure_during_a_turn_ends_it_and_leaves_no_row(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a turn goes on uploading into a namespace whose erasure has started
    (its next op is not answered CLAIM_LOST), or the erasure's census finds a row of
    the namespace left."""
    import hashlib
    import time
    from concurrent.futures import ThreadPoolExecutor

    org = worker_source_org(unique_org("assigned-erasure"))
    _agent_home(ch_client, org)
    at = {"org": org, "namespace": HOME}
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    made = _post(control_plane_url, host, "knowledge.source.worker_assign", _assignment(org))
    assert made.status_code == 200, made.text[:300]
    poll = {"org": org, "readers": ["pages"], "profile_digests": [DIGEST]}
    turn = _post(control_plane_url, worker, "knowledge.source.worker.claim", poll).json()
    assert turn["status"] == "claimed", turn

    def put(n: int) -> httpx.Response:
        text = f"Mooring log, entry {n}: the mast held through the squall."
        upload = {
            "document_id": f"page-{n}",
            "revision": "r1",
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "title": f"Entry {n}",
            "mime_type": "text/plain",
            "payload": text,
        }
        return _post(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**at, "name": "notes", "claim": turn["claim"], **upload},
        )

    first = put(0)
    assert first.status_code == 200 and first.json()["status"] == "stored", first.text[:300]

    def erase() -> httpx.Response:
        return httpx.post(
            f"{control_plane_url}/v1/erasure.request",
            json={
                "org": org,
                "scope_type": "namespace",
                "scope_value": HOME,
                "requester": "ops@example.com",
            },
            headers={"Authorization": f"Bearer {admin}"},
            timeout=180,
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        erasing = pool.submit(erase)
        # The turn uploads on while the erasure starts. Its first step retires the
        # source, and from then every op of the turn is refused; the refusal gives the
        # turn's lease up, which that step waits for.
        answers = []
        while not erasing.done() and (not answers or answers[-1].status_code == 200):
            answers.append(put(len(answers) + 1))
            time.sleep(0.5)  # inside the upload bucket's burst for the saga's whole run
        erased = erasing.result(timeout=180)
    lost = answers[-1] if answers[-1].status_code != 200 else put(999)
    assert lost.status_code == 409 and lost.json()["detail"]["code"] == "CLAIM_LOST", lost.text
    assert all(a.json()["status"] == "stored" for a in answers if a.status_code == 200)
    assert erased.status_code == 200, erased.text[:300]
    receipt = erased.json()
    assert receipt["status"] == "completed", receipt
    assert (receipt["residue"], receipt["residue_count"]) == ({}, 0) and receipt["verified_at"]
    assert receipt["census"] and set(receipt["census"].values()) == {0}
    # No live document or chunk of the namespace is left, uploaded before the erasure or
    # while it started.
    from server.knowledge.domain.live_chunks import live_chunk_sql

    for table, live in (
        ("loom.documents FINAL", "superseded_at IS NULL"),
        ("loom.chunks", live_chunk_sql(namespace="ns")),
    ):
        left = ch_client.query(
            f"SELECT count() FROM {table} WHERE org = {{org:String}} "
            f"AND namespace = {{ns:String}} AND {live}",
            parameters={"org": org, "ns": HOME},
        ).result_rows[0][0]
        assert left == 0, table
    assert put(1000).status_code == 409


ASSIGN = "knowledge.source.worker_assign"
PREVIEW = "knowledge.source.worker_assign_preview"
LOCK_TABLE = "loom._migration_lock"


def _send(
    base: str, token: str, op: str, body: dict[str, Any], request_id: str = "", key: str = ""
) -> httpx.Response:
    """The answer to one call, sent again past a rate limit's refusal. `request_id` is
    the id the server tags the call's statements with; `key` is an idempotency key."""
    headers = {"Authorization": f"Bearer {token}"}
    if request_id:
        headers["X-Request-Id"] = request_id
    if key:
        headers["Idempotency-Key"] = key
    return past_rate_limit_sync(
        lambda: httpx.post(f"{base}/v1/{op}", json=body, headers=headers, timeout=30)
    )


def _written(ch_client: Any, org: str) -> dict[str, list[tuple[Any, ...]]]:
    """What a call on a source of `org`'s home can leave behind: the registry rows with
    their versions, the sync state rows, the audit rows and the org's replay rows. An
    op's audit row waits in the table's async insert queue, flushed first."""
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    scope = "org = {org:String} AND namespace = {ns:String}"
    reads = {
        "registry": "SELECT name, version, active, items_json, config_json "
        f"FROM loom.knowledge_sources FINAL WHERE {scope}",
        "state": "SELECT state_key, state_value, detail, updated_at "
        f"FROM loom.code_index_state FINAL WHERE {scope}",
        "audit": f"SELECT event_type, request_id FROM loom.audit_log WHERE {scope}",
    }
    at = {"org": org, "ns": HOME}
    out = {
        table: sorted(ch_client.query(sql, parameters=at).result_rows)
        for table, sql in reads.items()
    }
    out["replay"] = sorted(
        ch_client.query(
            "SELECT operation FROM loom.idempotency FINAL WHERE org = {org:String}",
            parameters={"org": org},
        ).result_rows
    )
    return out


def _statements(ch_client: Any, op: str, request_id: str) -> list[tuple[str, list[str]]]:
    """Each statement the server ran for the calls of `op` whose request id starts with
    `request_id`, as (kind, tables), from the query log."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT query_kind, tables FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {tag:String}) ORDER BY event_time_microseconds",
        parameters={"tag": f"{op} {request_id}"},
    ).result_rows
    return [(str(kind), [str(t) for t in tables]) for kind, tables in rows]


def _inserts(statements: list[tuple[str, list[str]]], table: str) -> int:
    """How many of the statements insert into `table`."""
    return sum(1 for kind, tables in statements if kind == "Insert" and table in tables)


def test_a_preview_writes_no_row_no_state_and_no_audit_entry(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a preview of a new source or of a change writes a registry version, a
    sync state row, an audit row or a replay row, or takes the namespace's sources
    lease. The assignment and a keyed request beside it show that each of those tables
    takes a row from this caller, and that the query log shows a lease being taken."""
    org = worker_source_org(unique_org("assigned-preview-rows"))
    _agent_home(ch_client, org)
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    run = uuid.uuid4().hex[:8]
    body = _assignment(org)

    empty = _written(ch_client, org)
    assert empty == {"registry": [], "state": [], "audit": [], "replay": []}
    new = _send(control_plane_url, host, PREVIEW, body, f"pv-{run}-new", key=f"k-{run}-new")
    assert new.status_code == 200, new.text[:300]
    assert (new.json()["created"], new.json()["changed"]) == (True, True)
    assert _written(ch_client, org) == empty

    # The same caller's assignment and a keyed request write to each of the four.
    made = _send(control_plane_url, host, ASSIGN, body, f"as-{run}", key=f"k-{run}-assign")
    assert made.status_code == 200, made.text[:300]
    request = {"org": org, "namespace": HOME, "name": "notes", "full": False}
    asked = _send(
        control_plane_url, host, "knowledge.source.sync_now", request, key=f"k-{run}-sync"
    )
    assert asked.status_code == 200, asked.text[:300]

    def audited() -> dict[str, list[tuple[Any, ...]]] | None:
        # An op's audit row is written at the next async insert flush, after its answer.
        written = _written(ch_client, org)
        events = {event for event, _request in written["audit"]}
        return written if {ASSIGN, "knowledge.source.sync_now"} <= events else None

    stored = wait_until(audited, description="the assignment's and the sync's audit rows")
    assert [row[0] for row in stored["registry"]] == ["notes"]
    # Both keyed writes leave a replay row: the assignment's and the sync's.
    assert stored["state"] and stored["replay"] == [
        ("knowledge.source.sync_now",),
        (ASSIGN,),
    ]
    assert (ASSIGN, f"as-{run}") in stored["audit"]

    change = {**body, "items": [{"id": "page-0"}, {"id": "page-9"}]}
    for n in range(2):
        # The second call repeats the first one's key: a replayed answer would be a row.
        seen = _send(
            control_plane_url, host, PREVIEW, change, f"pv-{run}-change-{n}", key=f"k-{run}-change"
        )
        assert seen.status_code == 200, seen.text[:300]
        assert (seen.json()["created"], seen.json()["changed"]) == (False, True)
    assert _written(ch_client, org) == stored

    # Every statement of the three previews is a read, and none names the lease table;
    # the assignment's statements do, so a preview that took the lease would show here.
    # The keyed assignment takes two leases: its key's in-progress claim and the sources
    # lease.
    previews = _statements(ch_client, PREVIEW, f"pv-{run}-")
    assert previews and {kind for kind, _tables in previews} == {"Select"}, previews
    assert not [tables for _kind, tables in previews if LOCK_TABLE in tables]
    assigned = _statements(ch_client, ASSIGN, f"as-{run}")
    assert _inserts(assigned, LOCK_TABLE) == 2, assigned
    assert _inserts(assigned, "loom.knowledge_sources") == 1, assigned


@pytest.mark.parametrize(
    ("selection", "items"),
    [("selected", ["page-0", "page-1", "page-2"]), ("listed", ["space-1"])],
)
def test_a_preview_answers_the_rule_the_stored_source_then_shows(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    selection: str,
    items: list[str],
) -> None:
    """Fails when the previewed rule differs from the rule `knowledge.source.inspect`
    answers once the source is assigned, or when one of the three plain fields
    disagrees with that rule and the items the source then shows."""
    org = worker_source_org(unique_org("assigned-preview-rule"))
    _agent_home(ch_client, org)
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    body = {**_assignment(org), "selection": selection, "items": [{"id": i} for i in items]}
    seen = _send(control_plane_url, host, PREVIEW, body)
    assert seen.status_code == 200, seen.text[:300]
    preview = seen.json()
    made = _send(control_plane_url, host, ASSIGN, body)
    assert made.status_code == 200, made.text[:300]
    named = {"org": org, "namespace": HOME, "name": "notes"}
    shown = _send(control_plane_url, host, "knowledge.source.inspect", named).json()

    rule = shown["access_rule"]
    assert preview["access_rule"] == rule
    assert rule["reader_policy"] == "collection_wide"
    assert preview["stores_copy"] is rule["stores_copy"] is True
    assert preview["includes_later_matches"] is rule["later_matches"] is (selection == "listed")
    assert preview["item_count"] == len(shown["items"]) == len(items)
    assert preview["name"] == shown["name"] == "notes"


def test_a_preview_of_a_change_says_what_would_change(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a preview of a new source names an id, when a preview of a changed
    item list does not say a row would be written, or when the stored assignment sent
    again reads as a change."""
    org = worker_source_org(unique_org("assigned-preview-change"))
    _agent_home(ch_client, org)
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    body = _assignment(org)

    def preview(sent: dict[str, Any]) -> tuple[Any, ...]:
        seen = _send(control_plane_url, host, PREVIEW, sent)
        assert seen.status_code == 200, seen.text[:300]
        out = seen.json()
        return out["name"], out["source_id"], out["created"], out["changed"], out["item_count"]

    # The name is answered as the assignment stores it.
    assert preview({**body, "name": " Notes "}) == ("notes", "", True, True, 3)
    made = _send(control_plane_url, host, ASSIGN, body)
    assert made.status_code == 200, made.text[:300]
    source_id = made.json()["source_id"]
    fewer = {**body, "items": [{"id": "page-0"}]}
    assert preview(fewer) == ("notes", source_id, False, True, 1)
    assert preview(body) == ("notes", source_id, False, False, 3)
    # The preview of the change wrote none of it: the assignment still finds it to make.
    changed = _send(control_plane_url, host, ASSIGN, fewer).json()
    assert (changed["source_id"], changed["created"], changed["changed"]) == (
        source_id,
        False,
        True,
    )


def test_the_assignment_answer_is_unchanged(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the assignment's answer gains one of the preview's fields other than
    `switch`, which says what the call did."""
    org = worker_source_org(unique_org("assigned-answer"))
    _agent_home(ch_client, org)
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    for created in (True, False):
        made = _send(control_plane_url, host, ASSIGN, _assignment(org))
        assert made.status_code == 200, made.text[:300]
        answer = made.json()
        assert set(answer) == {"name", "source_id", "created", "changed", "switch"}
        assert (answer["name"], answer["created"], answer["changed"]) == ("notes", created, created)
        assert answer["switch"] == ""


@dataclasses.dataclass
class _Stage:
    """One refusal's own org, with what its case needs to set the refusal up."""

    base: str
    mint: Any
    ch: Any
    org: str

    def token(self, subject: str = HOST, role: str = "admin", **claims: Any) -> str:
        return str(
            self.mint(org=self.org, namespaces=[HOME], roles=[role], subject=subject, **claims)
        )

    def body(self, **changes: Any) -> dict[str, Any]:
        return {**_assignment(self.org), **changes}

    def assign(self) -> None:
        made = _send(self.base, self.token(), ASSIGN, self.body())
        assert made.status_code == 200, made.text[:300]


def _lent(stage: _Stage) -> tuple[str, dict[str, Any]]:
    stage.ch.insert(
        "loom.namespace_grants",
        [[stage.org, HOME, "sa:fleet:mate", "viewer", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    return stage.token(), stage.body()


def _managed(stage: _Stage) -> tuple[str, dict[str, Any]]:
    stage.assign()
    return stage.token(subject="other-admin"), stage.body(generation=2)


def _replaced(stage: _Stage) -> tuple[str, dict[str, Any]]:
    stage.assign()
    return stage.token(), stage.body(ref="notes-2")


def _native(stage: _Stage) -> tuple[str, dict[str, Any]]:
    seed_source(stage.ch, stage.org, HOME, name="notes")
    return stage.token(), stage.body()


def _full(stage: _Stage) -> tuple[str, dict[str, Any]]:
    from server.settings import settings

    for n in range(settings.knowledge_sources_max_per_namespace):
        seed_source(stage.ch, stage.org, HOME, name=f"decks-{n}")
    return stage.token(), stage.body()


def _retiring(stage: _Stage) -> tuple[str, dict[str, Any]]:
    stage.assign()
    remove = {"org": stage.org, "namespace": HOME, "name": "notes", "confirm": "notes"}
    removed = _send(stage.base, stage.token(), "knowledge.source.remove", remove)
    assert removed.status_code == 200, removed.text[:300]
    return stage.token(), stage.body()


def _erasing(stage: _Stage) -> tuple[str, dict[str, Any]]:
    stage.ch.insert(
        "loom.erasure_requests",
        [[uuid.uuid4(), stage.org, "namespace", HOME, "test", "in_progress", "", time.time_ns()]],
        column_names=[
            "id",
            "org",
            "scope_type",
            "scope_value",
            "requester",
            "status",
            "failure_reason",
            "version",
        ],
    )
    return stage.token(), stage.body()


# Each refusal of the assignment: its status, its code, and what sets it up and answers
# the token and the body both operations are then sent.
_REFUSALS: dict[str, tuple[int, str, Any]] = {
    "a writer": (403, "AUTH_INSUFFICIENT", lambda s: (s.token(role="writer"), s.body())),
    "a token bounded below the namespace": (
        403,
        "AUTH_INSUFFICIENT",
        lambda s: (s.token(read_user_id="dana"), s.body()),
    ),
    "the worker subject itself": (
        403,
        "SOURCE_WORKER_SELF_ASSIGNED",
        lambda s: (s.token(subject=WORKER), s.body()),
    ),
    "an agent's subject outside its own namespace": (
        422,
        "SOURCE_WORKER_NAMESPACE",
        lambda s: (s.token(), s.body(worker_subject="sa:fleet:other")),
    ),
    "a namespace its agent has lent": (409, "SOURCE_WORKER_NAMESPACE_SHARED", _lent),
    "a bad name": (422, "BAD_NAME", lambda s: (s.token(), s.body(name="No!"))),
    "a bad configuration": (422, "BAD_CONFIG", lambda s: (s.token(), s.body(generation=0))),
    "another administrator's source": (403, "SOURCE_MANAGED_BY_REGISTRANT", _managed),
    "another connection": (409, "SOURCE_REPLACED", _replaced),
    "a native source of the name": (422, "SOURCE_EXISTS", _native),
    "a full namespace": (422, "SOURCE_QUOTA", _full),
    "a name still retiring": (409, "SOURCE_RETIRING", _retiring),
    "an erasure that will still run": (409, "ERASURE_RUNNING", _erasing),
}


@pytest.mark.parametrize("case", sorted(_REFUSALS))
def test_a_preview_refuses_what_the_assignment_refuses(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, case: str
) -> None:
    """Fails when a preview answers a rule for an assignment that is refused, answers
    the refusal with another status or code than the assignment does, or leaves a row."""
    status, code, stage_up = _REFUSALS[case]
    org = worker_source_org(unique_org("assigned-preview-refusal"))
    _agent_home(ch_client, org)
    token, body = stage_up(_Stage(control_plane_url, mint_test_token, ch_client, org))
    before = _written(ch_client, org)
    preview = _send(control_plane_url, token, PREVIEW, body)
    assert _written(ch_client, org) == before
    assignment = _send(control_plane_url, token, ASSIGN, body)
    for answer in (preview, assignment):
        assert answer.status_code == status, answer.text[:300]
        assert answer.json()["detail"]["code"] == code, answer.text[:300]
        # A refusal carries no part of the answer.
        assert set(answer.json()) == {"detail"}
    assert before["registry"] == _written(ch_client, org)["registry"]


@pytest.mark.asyncio
async def test_a_preview_refuses_while_the_fleet_does_not_all_read_an_assigned_source(
    monkeypatch: pytest.MonkeyPatch, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a preview answers a rule while a live process may run a build that
    drops an assignment's worker subject: the assignment is refused then. Both handlers
    run in this process, where the fleet's answer can be set."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from unittest.mock import AsyncMock

    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.core import pg
    from server.core.ch import get_client
    from server.core.errors import OverloadedError
    from server.knowledge.api import models_sources as models
    from server.knowledge.app import assigned_sources as assigned
    from server.operations.base import Role

    org = worker_source_org(unique_org("assigned-preview-fleet"))
    _agent_home(ch_client, org)
    host = AuthInfo(
        subject=HOST, org=org, namespaces=(HOME,), roles=(Role.ADMIN,), is_service_account=True
    )
    monkeypatch.setattr(assigned.machines, "fleet_at", AsyncMock(return_value=False))
    ch = get_client()
    token = current_auth_var.set(host)
    try:
        await ch.connect()
        for handler, model in (
            (
                assigned.handle_knowledge_source_worker_assign_preview,
                models.KnowledgeSourceWorkerAssignPreviewInput,
            ),
            (
                assigned.handle_knowledge_source_worker_assign,
                models.KnowledgeSourceWorkerAssignInput,
            ),
        ):
            with pytest.raises(OverloadedError) as refused:
                await handler(model(**_assignment(org)))
            assert refused.value.status_code == 503
            assert refused.value.to_detail()["retry_after_s"] == 30
        assert _written(ch_client, org)["registry"] == []
        # With the fleet rolled out the same preview answers.
        monkeypatch.setattr(assigned.machines, "fleet_at", AsyncMock(return_value=True))
        out = await assigned.handle_knowledge_source_worker_assign_preview(
            models.KnowledgeSourceWorkerAssignPreviewInput(**_assignment(org))
        )
        assert (out.created, out.changed, out.source_id) == (True, True, "")
    finally:
        current_auth_var.reset(token)
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.mark.asyncio
async def test_previews_beside_assignments_write_only_the_assignments(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """A hundred previews beside ten assignments of one name, ten in flight with each
    assignment. Fails when the registry holds a version no assignment wrote, when an
    assignment is refused (a preview that held the sources lease past the assignment's
    wait answers it OVERLOADED), when a preview answers a state no assignment produced,
    or when a preview's statement is a write or names the lease table."""
    org = worker_source_org(unique_org("assigned-preview-load"))
    _agent_home(ch_client, org)
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    run = uuid.uuid4().hex[:8]
    # Ten lists that differ, so each assignment writes a row; and one no assignment sends.
    lists = [[{"id": f"page-{n}"} for n in range(size)] for size in range(1, 11)]
    never = [{"id": "never-assigned"}]

    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {host}"}, timeout=60
    ) as client:

        async def call(op: str, items: list[dict[str, str]], request_id: str) -> httpx.Response:
            body = {**_assignment(org), "items": items}
            tagged = {"X-Request-Id": request_id}
            return await past_rate_limit(
                lambda: client.post(f"/v1/{op}", json=body, headers=tagged)
            )

        source_id = ""
        for wave, items in enumerate(lists):
            sent = [never if n % 2 else items for n in range(10)]
            previews = [call(PREVIEW, sent[n], f"pv-{run}-{wave}-{n}") for n in range(10)]
            made, *seen = await asyncio.gather(call(ASSIGN, items, f"as-{run}-{wave}"), *previews)
            assert made.status_code == 200, made.text[:300]
            answer = made.json()
            assert (answer["created"], answer["changed"]) == (wave == 0, True)
            source_id = source_id or answer["source_id"]
            assert answer["source_id"] == source_id
            for n, preview in enumerate(seen):
                assert preview.status_code == 200, preview.text[:300]
                out = preview.json()
                assert out["item_count"] == len(sent[n])
                if out["created"]:
                    # Only before the first assignment landed is there no source.
                    assert wave == 0 and (out["source_id"], out["changed"]) == ("", True)
                    continue
                assert out["source_id"] == source_id
                # A list no assignment stored is always a change.
                assert out["changed"] or sent[n] == items

    stored = ch_client.query(
        "SELECT items_json FROM loom.knowledge_sources FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = 'notes'",
        parameters={"org": org, "ns": HOME},
    ).result_rows
    assert [json.loads(row[0]) for row in stored] == [lists[-1]]
    # The registry took ten rows, one an assignment, and no preview's statement wrote.
    assigned = _statements(ch_client, ASSIGN, f"as-{run}-")
    assert _inserts(assigned, "loom.knowledge_sources") == 10, assigned
    assert _inserts(assigned, LOCK_TABLE) == 10, assigned
    previews = _statements(ch_client, PREVIEW, f"pv-{run}-")
    assert previews and {kind for kind, _tables in previews} == {"Select"}, previews
    assert not [tables for _kind, tables in previews if LOCK_TABLE in tables]
