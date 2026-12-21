"""The stored-copy requirements of the source worker boundary, each on the path it holds
for: a source registered on the operator's source worker (owner-only copies in the
namespace's mirror, written by the sync pass) and a source assigned to a worker subject
(copies that are documents of the namespace, uploaded by the subject's own turn).

Server code runs in this process against the stores the server under test uses. The
registered source's worker is scripted: a channel that answers each resource's text, and
a directory that answers the registration's approval and worker account as current. The
registry, the sync states, the leases, the mirror, the documents, the heads and the
deliveries are the real ones. An assigned source's turn is driven op by op through the
handlers, as its worker subject. A fault is one function replaced for one call.

Most cases need the Postgres authority in the server and in this process and skip
without it; one needs a ClickHouse-only deployment and skips under Postgres."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import (
    GRANT_COLUMNS,
    grant_rows,
    past_rate_limit,
    seed_namespaces,
    unique_org,
)
from tests.integration.test_pg_authority import pg_authority as pg_authority
from tests.integration.test_pg_authority import pg_conn as pg_conn

pytestmark = pytest.mark.asyncio

TEAM, OWNER, MEMBER = "team", "olga", "mila"
HANDBOOK = "handbook"
RESOURCES = ("doc:one", "doc:two")
HOST, HOME, SUBJECT, NOTES = "host-control", "fleet-scout", "sa:fleet:scout", "notes"
DIGEST = "ab" * 32
PAGES = ("page-0", "page-1", "page-2")
# The ingestion jobs a refresh runs beside.
QUEUED = 200
# A statement Postgres refuses after the head's own statement ran in the transaction.
_NO_DELIVERY = (
    "INSERT INTO loom.knowledge_deliveries (no_such_column) "
    "VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, now() + make_interval(secs => $8))"
)


class _Stopped(RuntimeError):
    """The fault a test plants."""


def _once(real: Callable[..., Any]) -> Any:
    """`real`, whose first call raises instead."""
    raised: list[bool] = []

    async def faulty(*args: Any, **kwargs: Any) -> Any:
        if not raised:
            raised.append(True)
            raise _Stopped("stopped by the test")
        return await real(*args, **kwargs)

    return faulty


def _text(name: str) -> str:
    return f"Harbour ledger entry {name}. " + "Trim the lamp before the tide turns. " * 4


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
async def stores() -> AsyncIterator[None]:
    """The server package's own ClickHouse client, connected, and its Postgres pool closed
    afterwards: handlers, the sync pass and the read gate run in this process against the
    stores the server writes."""
    from server.core import pg
    from server.core.ch import get_client

    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    ch = get_client()
    await ch.connect()
    try:
        yield
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


@pytest.fixture
async def authority(control_plane_url: str) -> str:
    """`postgres` or `clickhouse`: the authority of the server under test, which this
    process must share."""
    from server.core import pg

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        served = str((await c.get("/v1/health")).json().get("storage_authority"))
    assert pg.enabled() == (served == "postgres"), "the pytest process needs the server's authority"
    return served


class _Worker:
    """A worker channel that answers each resource's text."""

    def __init__(self) -> None:
        self.texts = {i: _text(i) for i in RESOURCES}
        self.calls: list[tuple[str, str]] = []

    async def _answer(self, op: str, scope: Any, require_current: Any) -> str:
        self.calls.append((op, scope.resource_id))
        await require_current()
        return self.texts[scope.resource_id]

    async def copy(self, scope: Any, *, require_current: Any) -> Any:
        from server.knowledge.app.mcp_worker_read import WorkerDocument, WorkerReading

        text = await self._answer("copy", scope, require_current)
        document = WorkerDocument(
            resource_id=scope.resource_id,
            title=f"title {scope.resource_id}",
            text=text,
            revision="r1",
            source_link=None,
            mime_type="text/plain",
        )
        return WorkerReading(
            status="ok",
            request_id=uuid.uuid4(),
            fetched_at=int(time.time()),
            content_sha256=_sha(text),
            document=document,
        )

    async def check_access(self, scope: Any, *, require_current: Any) -> Any:
        from server.knowledge.app.mcp_worker_read import WorkerAccess

        text = await self._answer("check", scope, require_current)
        return WorkerAccess(
            status="ok",
            request_id=uuid.uuid4(),
            fetched_at=int(time.time()),
            content_sha256=_sha(text),
            document=None,
        )


def _copies_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings of a deployment that keeps worker copies, in this process."""
    from server.settings import settings

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", True)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(settings, "knowledge_source_worker_copy_concurrency", 1)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)


class _Registered:
    """A `snapshot` registration of two resources on a source worker, owned by `olga`."""

    def __init__(self, org: str) -> None:
        from server.knowledge.domain.mcp_identity import ResourceIdentity, resource_uri
        from server.knowledge.domain.mcp_worker_source import (
            WorkerSourceConfig,
            encode_worker_source,
        )

        self.org, self.worker = org, _Worker()
        self.src = encode_worker_source(
            org=org,
            namespace=TEAM,
            name=HANDBOOK,
            source_id=uuid.uuid4(),
            owner=OWNER,
            config=WorkerSourceConfig(
                version=1,
                worker_id=UUID(int=3),
                profile_digest="b" * 64,
                approval_generation=7,
                owner_connection_id=UUID(int=4),
                owner_connection_generation=9,
                selection_generation=1,
                mode="snapshot",
                reader_policy="owner_only",
            ),
            selection=tuple(ResourceIdentity(type="resource", id=i) for i in RESOURCES),
        )
        self.uris = [resource_uri(self.src.source_id, i) for i in RESOURCES]

    async def home(self) -> str:
        """The namespace's mirror, which holds the copies."""
        from server.knowledge.store import mirrors

        (mirror,) = await mirrors.mirrors_of(self.org, [TEAM], live_only=True)
        return mirror

    async def attempt(self) -> str:
        """One pass over the source; how its turn ended, as its sync state reads."""
        from server.knowledge.app import source_sync
        from server.knowledge.store import sources

        await source_sync.run_sync(org=self.org, namespace=TEAM, only=HANDBOOK)
        held = {HANDBOOK: self.src.source_id}
        state = (await sources.read_states(self.org, TEAM, held)).get(HANDBOOK) or {}
        return str(json.loads(state.get("detail") or "{}").get("status") or "")

    async def first_copy(self) -> None:
        """A turn that stores the first resource's copy alone: one document a pass, so the
        second resource waits for a pass with room."""
        from server.settings import settings

        with pytest.MonkeyPatch.context() as bound:
            bound.setattr(settings, "knowledge_source_mirror_documents_per_pass", 1)
            assert await self.attempt() == "ok"

    async def finish(self) -> None:
        """A pass ends its own turn."""

    async def detail(self) -> dict[str, Any]:
        """The source's sync state under its mirror: each copy's entry and the listing."""
        from server.knowledge.store import sources

        sid = self.src.source_id
        mirror = await self.home()
        state = (await sources.read_states(self.org, mirror, {sid: sid}, maps=True)).get(sid) or {}
        return dict(json.loads(state.get("detail") or "{}"))

    async def confirmed(self) -> dict[str, str]:
        """Each resource's confirmation time, for those that have one."""
        from server.knowledge.domain.mcp_identity import resource_digest
        from server.knowledge.domain.mcp_worker_source import WORKER_COPIES

        entries = (await self.detail()).get(WORKER_COPIES) or {}
        found = {i: (entries.get(resource_digest(i)) or {}).get("verified_at") for i in RESOURCES}
        return {i: str(at) for i, at in found.items() if at}

    async def listing(self) -> datetime | None:
        """The start of the source's listing row, None without one."""
        from server.knowledge.store import source_access

        rows = await source_access.listings(self.org, [(await self.home(), self.src.source_id)])
        return rows[0]["started_at"] if rows else None

    async def move_back(self, seconds: int, resources: tuple[str, ...] = RESOURCES) -> None:
        """Move the listing and the confirmations of `resources` `seconds` into the past,
        as that much time without a turn leaves them."""
        from server.knowledge.app import source_sync_worker
        from server.knowledge.domain.mcp_identity import resource_digest
        from server.knowledge.domain.mcp_worker_source import WORKER_COPIES
        from server.knowledge.store import mirrors, sources

        detail, by = await self.detail(), timedelta(seconds=seconds)
        for resource in resources:
            entry = detail[WORKER_COPIES][resource_digest(resource)]
            entry["verified_at"] = (datetime.fromisoformat(entry["verified_at"]) - by).isoformat()
        listed = datetime.fromisoformat(detail[source_sync_worker._LISTED]) - by
        detail[source_sync_worker._LISTED] = listed.isoformat()
        mirror, sid = await self.home(), self.src.source_id
        await sources.write_state(
            self.org, mirror, sid, source_id=sid, state_value="", detail=detail
        )
        await mirrors.record_listing(self.org, mirror, sid, HANDBOOK, listed)

    async def admitted(self, subject: str) -> tuple[bool, set[str]]:
        """A read by `subject`, a member of the namespace in a protected personal session:
        whether its plan serves the source, and the resources whose copy it admits."""
        from server.auth.context import current_auth_var
        from server.auth.jwt import AuthInfo
        from server.core import request_work
        from server.knowledge.app import source_access
        from server.operations.base import Role

        auth = AuthInfo(
            subject=subject,
            org=self.org,
            namespaces=(TEAM,),
            roles=(Role.VIEWER,),
            is_service_account=False,
            session_id=f"session-{subject}",
            session_protection=True,
            issued_at=int(time.time()),
        )
        mirror = await self.home()
        token = current_auth_var.set(auth)
        try:
            with request_work.bind(request_work.RequestWork()):
                plan = await source_access.prepare(self.org, [TEAM])
                serves = plan.serves(TEAM, self.src.source_id)
                found = await plan.check(
                    [{"namespace": mirror, "source_uri": u} for u in self.uris]
                )
        finally:
            current_auth_var.reset(token)
        held = {item.candidate["source_uri"] for item in found}
        return serves, {i for i, uri in zip(RESOURCES, self.uris, strict=True) if uri in held}


@pytest.fixture
async def registered(
    stores: None, ch_client: Any, worker_source_org: Any, monkeypatch: pytest.MonkeyPatch
) -> _Registered:
    """A registered source in an org of its own, its worker and directory scripted where
    the turn and the read gate read them."""
    from server.core.ch import get_client
    from server.knowledge.app import connected_accounts, mcp_worker_runtime, source_sync_worker
    from server.knowledge.app.mcp_worker_authority import CurrentConnection
    from server.knowledge.app.mcp_worker_protected import LiveSourceDirectory
    from server.knowledge.domain.mcp_worker_source import ReaderConnection
    from server.knowledge.store import sources

    world = _Registered(worker_source_org(unique_org("wbr-registered")))

    async def connection(org: str, namespace: str, owner: str, wid: UUID, cid: UUID) -> Any:
        return CurrentConnection(ReaderConnection(owner, wid, cid, 9, "b" * 64), True)

    async def spellings(org: str, subject: str) -> list[str]:
        return [subject]

    directory = LiveSourceDirectory(
        source=sources.get_source,
        connection=connection,
        enrollment=AsyncMock(return_value=None),
        worker=lambda _worker_id: world.worker,
        worker_approval=AsyncMock(return_value=7),
        fence_delivery=AsyncMock(),
        owner_standing=connected_accounts.worker_owner_standing,
    )
    routes = SimpleNamespace(permits=lambda *_: True)
    monkeypatch.setattr(source_sync_worker, "current_directory", lambda: directory)
    monkeypatch.setattr(source_sync_worker, "current_routes", lambda: routes)
    monkeypatch.setattr(mcp_worker_runtime, "current_directory", lambda: directory)
    monkeypatch.setattr(connected_accounts, "_standing", AsyncMock())
    monkeypatch.setattr(connected_accounts.aliases, "verified_spellings", spellings)
    _copies_on(monkeypatch)
    seeds = [(world.org, TEAM, who, "writer", "ada", 1) for who in (OWNER, MEMBER)]
    await grant_rows(get_client(), [dict(zip(GRANT_COLUMNS, seed, strict=True)) for seed in seeds])
    await sources.insert_worker_registration(world.src)
    return world


class _Assigned:
    """The source `notes`, assigned to the worker subject of the agent `scout` in its home."""

    _OPS = {
        "claim": ("handle_knowledge_source_worker_claim", "KnowledgeSourceWorkerClaimInput"),
        "stored": ("handle_knowledge_source_worker_stored", "KnowledgeSourceWorkerStoredInput"),
        "put": ("handle_knowledge_source_worker_put", "KnowledgeSourceWorkerPutInput"),
        "commit": ("handle_knowledge_source_worker_commit", "KnowledgeSourceWorkerCommitInput"),
    }

    def __init__(self, org: str, source_id: str) -> None:
        from server.knowledge.domain.assigned_source import assigned_uri

        self.org, self.source_id = org, source_id
        self.uris = [assigned_uri(source_id, page) for page in PAGES]
        self.claim = ""
        # What each put of the last attempt answered, by document.
        self.puts: dict[str, str] = {}

    async def home(self) -> str:
        return HOME

    async def op(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """One turn op through its handler, as the worker subject."""
        from server.auth.context import current_auth_var
        from server.auth.jwt import AuthInfo
        from server.knowledge.api import models_source_worker as wire
        from server.knowledge.app import source_worker_turns as turns
        from server.operations.base import Role

        handler, model = self._OPS[op]
        auth = AuthInfo(
            subject=SUBJECT,
            org=self.org,
            namespaces=(HOME,),
            roles=(Role.WRITER,),
            is_service_account=True,
        )
        token = current_auth_var.set(auth)
        try:
            answer = await getattr(turns, handler)(getattr(wire, model)(org=self.org, **body))
        finally:
            current_auth_var.reset(token)
        return dict(answer.model_dump())

    def _scope(self) -> dict[str, str]:
        return {"namespace": HOME, "name": NOTES, "claim": self.claim}

    async def first_copy(self) -> None:
        """The turn's first upload alone."""
        assert await self.attempt(PAGES[:1]) == "ok"

    async def attempt(self, pages: tuple[str, ...] = PAGES) -> str:
        """Uploads of the turn, under a claim taken once: `ok` when every one of `pages` is
        stored, `failed` at the first put that raises, as the worker is answered an error."""
        if not self.claim:
            claimed = await self.op("claim", {"readers": ["pages"], "profile_digests": [DIGEST]})
            assert claimed["status"] == "claimed", claimed
            self.claim = claimed["claim"]
        held = await self.op("stored", {**self._scope(), "after": ""})
        self.puts = {i["document_id"]: "held" for i in held["items"] if i["searchable"]}
        for page in pages:
            text = _text(page)
            upload = {
                "document_id": page,
                "revision": "r1",
                "text_sha256": _sha(text),
                "title": f"Page {page}",
                "mime_type": "text/plain",
                "payload": text,
            }
            try:
                self.puts[page] = (await self.op("put", {**self._scope(), **upload}))["status"]
            except Exception:  # noqa: BLE001 — a put that raises is answered as an error
                return "failed"
            assert self.puts[page] in ("stored", "unchanged"), self.puts
        return "ok"

    async def finish(self) -> None:
        """The turn's last commit, which ends it."""
        counts = {"listed": len(PAGES), "uploaded": len(PAGES), "unchanged": 0}
        last = {"seq": 1, "done": True, "listing": "complete", "counts": counts}
        done = await self.op("commit", {**self._scope(), **last})
        assert done["status"] == "ok", done


@pytest.fixture
async def assigned(stores: None, ch_client: Any, worker_source_org: Any) -> _Assigned:
    """An assigned source in an org of its own: the agent's home, and the assignment made
    through its handler by the host."""
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.core.ch import get_client
    from server.knowledge.api.models_sources import KnowledgeSourceWorkerAssignInput
    from server.knowledge.app.assigned_sources import handle_knowledge_source_worker_assign
    from server.operations.base import Role

    org = worker_source_org(unique_org("wbr-assigned"))
    seed_namespaces(
        ch_client,
        [{"org": org, "namespace": HOME, "owner_email": SUBJECT, "tags": ["machine:fleet"]}],
    )
    seed = (org, HOME, SUBJECT, "admin", SUBJECT, 1)
    await grant_rows(get_client(), [dict(zip(GRANT_COLUMNS, seed, strict=True))])
    host = AuthInfo(
        subject=HOST, org=org, namespaces=("*",), roles=(Role.ADMIN,), is_service_account=True
    )
    token = current_auth_var.set(host)
    try:
        made = await handle_knowledge_source_worker_assign(
            KnowledgeSourceWorkerAssignInput(
                org=org,
                namespace=HOME,
                name=NOTES,
                worker_subject=SUBJECT,
                reader="pages",
                ref=f"{HOME}-1",
                generation=1,
                profile_digest=DIGEST,
                selection="listed",
                changed_since=True,
                items=[{"id": "space"}],
            )
        )
    finally:
        current_auth_var.reset(token)
    return _Assigned(org, made.source_id)


@pytest.fixture
def world(request: pytest.FixtureRequest) -> Any:
    """The source of the path a test is parametrized with."""
    return request.getfixturevalue(request.param)


_BOTH = pytest.mark.parametrize("world", ["registered", "assigned"], indirect=True)


async def _head(conn: Any, org: str, namespace: str, uri: str) -> dict[str, Any] | None:
    row = await conn.fetchrow(
        "SELECT version, revision, deleted FROM loom.knowledge_heads "
        "WHERE org = $1 AND namespace = $2 AND source_uri = $3",
        org,
        namespace,
        uri,
    )
    return dict(row) if row else None


async def _owed(conn: Any, org: str, namespace: str, uri: str) -> int:
    """The deliveries of the address still owed to ClickHouse."""
    return int(
        await conn.fetchval(
            "SELECT count(*) FROM loom.knowledge_deliveries "
            "WHERE org = $1 AND namespace = $2 AND source_uri = $3 AND NOT settled",
            org,
            namespace,
            uri,
        )
    )


def _document(ch: Any, org: str, namespace: str, uri: str) -> int | None:
    """The version of the live `loom.documents` row at the address, None without one."""
    rows = ch.query(
        "SELECT version FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri = {uri:String} AND superseded_at IS NULL",
        parameters={"org": org, "ns": namespace, "uri": uri},
    ).result_rows
    return int(rows[0][0]) if rows else None


def _chunks(ch: Any, org: str, namespace: str, uri: str) -> tuple[int, list[int]]:
    """The live chunks at the address: how many, and the document versions they carry."""
    from server.knowledge.domain.live_chunks import LIVE_CHUNK_SQL_ALL

    rows = ch.query(
        "SELECT count(), arraySort(groupUniqArray(doc_version)) FROM loom.chunks "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
        f"AND {LIVE_CHUNK_SQL_ALL}",
        parameters={"org": org, "ns": namespace, "uri": uri},
    ).result_rows
    return int(rows[0][0]), [int(v) for v in rows[0][1]]


async def _committed_once(conn: Any, ch: Any, world: Any, uri: str) -> None:
    """One head at its first revision, its delivery published, one live chunk set."""
    home = await world.home()
    head = await _head(conn, world.org, home, uri)
    assert head is not None and (head["revision"], head["deleted"]) == (1, False), head
    assert await _owed(conn, world.org, home, uri) == 0
    assert _document(ch, world.org, home, uri) == head["version"]
    count, versions = _chunks(ch, world.org, home, uri)
    assert count > 0 and versions == [head["version"]], (count, versions, head)


async def _nothing_committed(conn: Any, ch: Any, world: Any, uri: str) -> None:
    """No head, no delivery and no documents row at the address."""
    home = await world.home()
    assert await _head(conn, world.org, home, uri) is None
    assert await _owed(conn, world.org, home, uri) == 0
    assert _document(ch, world.org, home, uri) is None


@_BOTH
async def test_the_head_and_the_delivery_obligation_commit_together(
    pg_conn: Any, world: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the head and its delivery are written in two transactions: the delivery's
    statement fails after the head's ran, and the head must not survive it."""
    from server.knowledge.store import pg_documents

    with monkeypatch.context() as fault:
        fault.setattr(pg_documents, "_INSERT_DELIVERY", _NO_DELIVERY)
        assert await world.attempt() == "failed"
    for uri in world.uris:
        await _nothing_committed(pg_conn, ch_client, world, uri)

    assert await world.attempt() == "ok"
    await world.finish()
    for uri in world.uris:
        await _committed_once(pg_conn, ch_client, world, uri)


async def _first_turn(registered: _Registered, conn: Any, ch: Any) -> None:
    """The turn stops after both copies are committed and before their confirmation is
    recorded: the write of the source's listing raises."""
    from server.knowledge.store import mirrors

    worker = registered.worker
    with pytest.MonkeyPatch.context() as fault:
        fault.setattr(mirrors, "record_listing", _once(mirrors.record_listing))
        assert await registered.attempt() == "failed"
    home = await registered.home()
    heads = [await _head(conn, registered.org, home, uri) for uri in registered.uris]
    assert all(h is not None and not h["deleted"] for h in heads), heads
    assert await registered.listing() is None and await registered.confirmed() == {}
    assert await registered.admitted(OWNER) == (False, set())
    assert await registered.admitted(MEMBER) == (False, set())

    # The next pass confirms both copies with access checks: no copy request, nothing
    # embedded again, and the owner alone is then admitted to both.
    chunks = [_chunks(ch, registered.org, home, uri) for uri in registered.uris]
    worker.calls.clear()
    assert await registered.attempt() == "ok"
    assert worker.calls == [("check", "doc:one"), ("check", "doc:two")]
    assert [_chunks(ch, registered.org, home, uri) for uri in registered.uris] == chunks
    assert [await _head(conn, registered.org, home, uri) for uri in registered.uris] == heads
    assert await registered.admitted(OWNER) == (True, set(RESOURCES))
    assert await registered.admitted(MEMBER) == (False, set())


async def _stale_confirmation(registered: _Registered, conn: Any, ch: Any) -> None:
    """Both copies are confirmed, then nothing confirms them for longer than
    `knowledge_source_acl_stale_seconds`."""
    assert await registered.attempt() == "ok"
    assert await registered.admitted(OWNER) == (True, set(RESOURCES))
    await registered.move_back(3600 + 60)
    assert await registered.admitted(OWNER) == (False, set())
    assert await registered.admitted(MEMBER) == (False, set())
    home = await registered.home()
    for uri in registered.uris:  # the copies stay stored, unserved
        assert _document(ch, registered.org, home, uri) is not None

    registered.worker.calls.clear()
    assert await registered.attempt() == "ok"
    assert registered.worker.calls == [("check", "doc:one"), ("check", "doc:two")]
    assert await registered.admitted(OWNER) == (True, set(RESOURCES))
    assert await registered.admitted(MEMBER) == (False, set())


async def _late_first_copy(registered: _Registered, conn: Any, ch: Any) -> None:
    """A resource gets its first copy in a later turn, beside a confirmed copy of the same
    source, and that turn's state write is lost. The gate reads the source's listing, so
    the owner is served the copy the worker read as the owner in that turn; the next turn
    checks it first."""
    from server.knowledge.app import source_sync

    await registered.first_copy()
    assert set(await registered.confirmed()) == {"doc:one"}
    assert await registered.admitted(OWNER) == (True, {"doc:one"})
    listed = await registered.listing()

    with pytest.MonkeyPatch.context() as fault:
        fault.setattr(source_sync, "_write_state", _once(source_sync._write_state))
        await registered.attempt()
    home = await registered.home()
    assert _document(ch, registered.org, home, registered.uris[1]) is not None
    assert set(await registered.confirmed()) == {"doc:one"}  # the second one's was lost
    assert await registered.listing() == listed
    assert await registered.admitted(OWNER) == (True, set(RESOURCES))
    assert await registered.admitted(MEMBER) == (False, set())

    # Past half the stale window the first copy's check is due as well: the copy with no
    # confirmation goes first, and the turn records its confirmation.
    await registered.move_back(40 * 60, ("doc:one",))
    registered.worker.calls.clear()
    assert await registered.attempt() == "ok"
    assert registered.worker.calls == [("check", "doc:two"), ("check", "doc:one")]
    assert set(await registered.confirmed()) == set(RESOURCES)
    for uri in registered.uris:  # no interruption retired a copy
        assert _document(ch, registered.org, home, uri) is not None


@pytest.mark.parametrize(
    "case",
    [_first_turn, _stale_confirmation, _late_first_copy],
    ids=["first_turn", "stale_confirmation", "late_first_copy"],
)
async def test_a_head_without_a_current_confirmation_is_not_served(
    pg_conn: Any, registered: _Registered, ch_client: Any, case: Any
) -> None:
    """Fails when a copy is served with no current listing of its source, when a copy
    without a confirmation is not the first one checked, or when an interruption retires
    a copy. A second member of the namespace is admitted to nothing in every case."""
    await case(registered, pg_conn, ch_client)


@_BOTH
async def test_index_delivery_recovers_after_the_commit(
    pg_conn: Any, world: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy whose publication was interrupted is never published, or when a
    registered source is listed before it is: the commit's own insert of the documents
    row raises, so the delivery stays owed."""
    from server.knowledge.app import pg_delivery
    from server.knowledge.domain.sources import mirror_uri_suffix
    from server.knowledge.store import documents

    registered = isinstance(world, _Registered)
    with monkeypatch.context() as fault:
        fault.setattr(documents, "publish", _once(documents.publish))
        assert await world.attempt() == "ok"
    home, uri = await world.home(), world.uris[0]
    head = await _head(pg_conn, world.org, home, uri)
    assert head is not None and not head["deleted"]
    assert _document(ch_client, world.org, home, uri) is None
    assert await _owed(pg_conn, world.org, home, uri) == 1
    if registered:
        suffix = mirror_uri_suffix(world.src.source_id)
        assert await documents.publications_owed(world.org, home, suffix) == "owed"
        assert await world.listing() is None
        assert await world.admitted(OWNER) == (False, set())

    await pg_conn.execute(
        "UPDATE loom.knowledge_deliveries SET lease_until = now() - interval '1 second' "
        "WHERE org = $1 AND namespace = $2",
        world.org,
        home,
    )
    # This process's pass, or the server's delivery worker when it claims first.
    deadline = time.monotonic() + 60
    while _document(ch_client, world.org, home, uri) is None and time.monotonic() < deadline:
        await pg_delivery.publish_due(100)
        await asyncio.sleep(0.2)
    assert _document(ch_client, world.org, home, uri) == head["version"]

    async def settled() -> bool:
        return await _owed(pg_conn, world.org, home, uri) == 0

    # The publisher settles its delivery after the insert.
    await eventually(settled, max_wait=30, description="the delivery to settle")
    assert await _head(pg_conn, world.org, home, uri) == head
    if registered:
        assert await world.attempt() == "ok"
        assert await world.listing() is not None
        assert await world.admitted(OWNER) == (True, set(RESOURCES))
    await world.finish()


async def test_a_registered_source_is_not_refreshed_without_the_postgres_authority_and_ingestion_still_works(
    authority: str,
    stores: None,
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Fails when the runtime a ClickHouse-only server starts opens a worker directory,
    when a pass there calls the worker or writes a worker copy, or when ingestion is
    refused there."""
    from server.knowledge.app import mcp_worker_runtime
    from server.knowledge.app.mcp_worker_read import WorkerReadChannel
    from server.knowledge.store import sources

    if authority == "postgres":
        pytest.skip("needs a deployment without the Postgres authority")
    called: list[str] = []

    async def refuse(self: Any, *_a: Any, **_k: Any) -> Any:
        called.append("worker")
        raise AssertionError("a ClickHouse-only pass sent the worker a request")

    monkeypatch.setattr(WorkerReadChannel, "copy", refuse)
    monkeypatch.setattr(WorkerReadChannel, "check_access", refuse)
    _copies_on(monkeypatch)
    world = _Registered(worker_source_org(unique_org("wbr-ch-only")))
    ch_client.insert(
        "loom.namespace_grants",
        [[world.org, TEAM, OWNER, "writer", "ada", 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    await sources.insert_worker_registration(world.src)

    # The runtime a server starts: without the Postgres authority it opens no directory
    # and does not read the routes file.
    async with mcp_worker_runtime.source_worker_runtime(str(tmp_path / "routes.json")):
        assert mcp_worker_runtime.current_directory() is None
        assert await world.attempt() == "unavailable"
    assert not called
    home = await world.home()
    for uri in world.uris:
        assert _document(ch_client, world.org, home, uri) is None
        assert _chunks(ch_client, world.org, home, uri) == (0, [])
    assert await world.listing() is None and await world.confirmed() == {}

    # Ordinary ingestion in the same namespace goes on.
    token = mint_test_token(org=world.org, namespaces=[TEAM], roles=["writer"], subject="ada")
    at = {"org": world.org, "namespace": TEAM, "source_uri": "notes/tide-table.md"}
    text = "The tide table hangs by the chart room door."
    async with httpx.AsyncClient(
        base_url=control_plane_url, timeout=60, headers={"Authorization": f"Bearer {token}"}
    ) as c:
        added = await past_rate_limit(
            lambda: c.post("/v1/knowledge.add", json={**at, "content": text})
        )
        assert added.status_code == 200, added.text[:300]
        read = await past_rate_limit(lambda: c.post("/v1/knowledge.get", json=at))
    assert read.status_code == 200 and read.json()["content"] == text, read.text[:300]


async def test_an_assigned_source_syncs_under_either_authority(
    authority: str,
    assigned: _Assigned,
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
) -> None:
    """Fails when an assigned source's turn needs the Postgres authority, or when its
    copies are not documents every reader of the namespace finds."""
    from server.core import pg

    assert await assigned.attempt() == "ok"
    await assigned.finish()
    assert assigned.puts == dict.fromkeys(PAGES, "stored")
    for uri in assigned.uris:
        version = _document(ch_client, assigned.org, HOME, uri)
        assert version is not None
        if authority == "postgres":
            head = await pg.fetchrow(
                "SELECT version, deleted, (SELECT count(*) FROM loom.knowledge_deliveries d "
                "WHERE (d.org, d.namespace, d.source_uri) = (h.org, h.namespace, h.source_uri) "
                "AND NOT d.settled) AS owed FROM loom.knowledge_heads h "
                "WHERE org = $1 AND namespace = $2 AND source_uri = $3",
                assigned.org,
                HOME,
                uri,
            )
            assert head is not None
            assert (head["version"], head["deleted"], head["owed"]) == (version, False, 0)

    reader = mint_test_token(org=assigned.org, namespaces=[HOME], roles=["viewer"], subject="rita")
    async with httpx.AsyncClient(
        base_url=control_plane_url, timeout=60, headers={"Authorization": f"Bearer {reader}"}
    ) as c:
        for page, uri in zip(PAGES, assigned.uris, strict=True):
            body = {"org": assigned.org, "namespace": HOME, "query": _text(page), "limit": 10}
            found = await past_rate_limit(
                lambda body=body: c.post("/v1/knowledge.search", json=body)
            )
            assert found.status_code == 200, found.text[:300]
            assert uri in {hit["source_uri"] for hit in found.json()["results"]}, (page, found.text)


async def _queue_jobs(org: str, namespace: str) -> None:
    """QUEUED ingestion jobs of the namespace, each due after a job's 30 days have ended,
    so no worker runs one in this run or in a later one."""
    from server.core import pg
    from server.knowledge.store import ingestions, pg_jobs

    later = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=31)
    rows = [
        ingestions.ingestion_row(
            org=org,
            namespace=namespace,
            ingestion_id=str(uuid.uuid4()),
            source_uri=f"queued/{n}.md",
            upload_id=str(uuid.uuid4()),
            sha256="a" * 64,
            state="pending",
            next_attempt_at=later,
        )
        for n in range(QUEUED)
    ]
    save = pg_jobs.insert if pg.enabled() else ingestions.insert_ingestion
    for start in range(0, QUEUED, 4):
        await asyncio.gather(*(save(row) for row in rows[start : start + 4]))


async def _jobs(ch: Any, org: str, copies: list[str]) -> tuple[int, int, int]:
    """The org's ingestion jobs in the store that holds them: how many, how many are
    still queued, and how many name one of `copies`."""
    from server.core import pg

    if pg.enabled():
        row = await pg.fetchrow(
            "SELECT count(*) AS jobs, count(*) FILTER (WHERE state = 'pending') AS queued, "
            "count(*) FILTER (WHERE row->>'source_uri' = ANY($2::text[])) AS named "
            "FROM loom.knowledge_jobs WHERE org = $1",
            org,
            copies,
        )
        return int(row["jobs"]), int(row["queued"]), int(row["named"])
    rows = ch.query(
        "SELECT count(), countIf(state = 'pending'), countIf(has({copies:Array(String)}, "
        "source_uri)) FROM loom.knowledge_ingestions FINAL WHERE org = {org:String}",
        parameters={"org": org, "copies": copies},
    ).result_rows
    return int(rows[0][0]), int(rows[0][1]), int(rows[0][2])


@_BOTH
async def test_a_refresh_takes_no_ingestion_job_and_a_full_ingestion_queue_does_not_delay_it(
    authority: str, world: Any, ch_client: Any
) -> None:
    """Fails when a copy is written through an ingestion job, or when a turn waits on the
    ingestion queue: the turn completes while every queued job is still queued."""
    from server.core import pg

    if isinstance(world, _Registered) and authority != "postgres":
        pytest.skip("a registered source is refreshed only under the Postgres authority")
    namespace = TEAM if isinstance(world, _Registered) else HOME
    try:
        await _queue_jobs(world.org, namespace)
        assert await _jobs(ch_client, world.org, world.uris) == (QUEUED, QUEUED, 0)

        assert await world.attempt() == "ok"
        await world.finish()
        home = await world.home()
        for uri in world.uris:
            assert _document(ch_client, world.org, home, uri) is not None
            assert _chunks(ch_client, world.org, home, uri)[0] > 0
        assert await _jobs(ch_client, world.org, world.uris) == (QUEUED, QUEUED, 0)
    finally:
        if authority == "postgres":
            # The test's own queue, passed or failed. The ClickHouse rows are never due.
            await pg.execute("DELETE FROM loom.knowledge_jobs WHERE org = $1", world.org)
            assert not await pg.fetchval(
                "SELECT count(*) FROM loom.knowledge_jobs WHERE org = $1", world.org
            )


@_BOTH
async def test_the_server_stops_between_the_workers_answer_and_the_commit(
    pg_conn: Any, world: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write interrupted after the worker's answer leaves half a copy, retires
    an older copy, or is committed twice once it is sent again. The registered turn's
    write raises; the assigned upload's upsert raises, and its worker sends the upload
    again under the claim it holds."""
    from server.knowledge.app import source_sync, writes

    registered = isinstance(world, _Registered)
    first, late = world.uris[0], world.uris[1]
    await world.first_copy()
    earlier = await _snapshot(pg_conn, ch_client, world, first)
    listed = await world.listing() if registered else None
    with monkeypatch.context() as fault:
        if registered:
            world.worker.calls.clear()
            fault.setattr(source_sync, "write_document", _once(source_sync.write_document))
        else:
            fault.setattr(writes, "handle_knowledge_upsert", _once(writes.handle_knowledge_upsert))
        assert await world.attempt() == "failed"
    await _nothing_committed(pg_conn, ch_client, world, late)
    assert _chunks(ch_client, world.org, await world.home(), late) == (0, [])
    if registered:
        # The worker's answer had arrived; no confirmation and no listing follow from it.
        assert world.worker.calls == [("copy", "doc:two")]
        assert set(await world.confirmed()) == {"doc:one"} and await world.listing() == listed
    assert await _snapshot(pg_conn, ch_client, world, first) == earlier

    # Sent again, the resource is read once more and committed once.
    if registered:
        world.worker.calls.clear()
    assert await world.attempt() == "ok"
    await world.finish()
    if registered:
        assert world.worker.calls == [("copy", "doc:two")]
        assert set(await world.confirmed()) == set(RESOURCES)
    else:
        assert (world.puts[PAGES[0]], world.puts[PAGES[1]]) == ("unchanged", "stored")
    await _committed_once(pg_conn, ch_client, world, late)
    assert await _snapshot(pg_conn, ch_client, world, first) == earlier


async def _snapshot(conn: Any, ch: Any, world: Any, uri: str) -> tuple[Any, ...]:
    """A stored copy as an interruption must leave it: its head, its documents row and
    its live chunks."""
    home = await world.home()
    head = await _head(conn, world.org, home, uri)
    assert head is not None and not head["deleted"]
    return (
        head["version"],
        head["revision"],
        _document(ch, world.org, home, uri),
        _chunks(ch, world.org, home, uri),
    )
