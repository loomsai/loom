"""Assigned-source sync with many sources in one org, against ClickHouse and the server:
every source's first import, all of them expired at once, the retirement queue drained
and every source imported again; and the rows an upload reads beside the documents other
writers hold in its namespace.

A turn is driven op by op as the worker package's engine sends it (`run_turn`: claim,
stored, a put a document, a commit a page, the last commit): that package is not installed
beside the server. Each agent's home is seeded as its first exchange leaves it and its
source is assigned through the op's handler; a source's state and a queue entry are moved
back in time through `ch_client`, as a silent worker and a waited-out entry leave them.

`LOOM_LOAD_SOURCES` and `LOOM_LOAD_DOCUMENTS` size the first test (80 and 5 without
them: two pages of the retirement queue, so each drain pages across passes).
`LOOM_LOAD_LEG=deep` or `saturation` runs one measured leg, which no CI job runs;
`LOOM_LOAD_BUSY`, `LOOM_LOAD_LATE` and `LOOM_LOAD_LISTED` size the saturation leg (50, 5
and 200 without them); the same run at 18, 2 and 10 is a test of every run, which bounds
what a trust domain that starts late waits beside a busy one. `LOOM_LOAD_OTHERS` sizes
the upload-reads test (2000 without it). The first test, the upload-reads test, the late
trust domain's test and each leg print one `document-worker-load` line of JSON with what
they measured."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import heapq
import itertools
import json
import math
import os
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

import httpx
import pytest

from server.auth.agents import trust_of
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import pg, ratelimit
from server.core.ch import get_client
from server.core.errors import RateLimitedError
from server.knowledge.api import models_source_worker as wire
from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
from server.knowledge.api.models_sources import (
    KnowledgeSourceRemoveInput,
    KnowledgeSourceWorkerAssignInput,
)
from server.knowledge.app import source_retirements as cleanup
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import sources as source_ops
from server.knowledge.app import writes
from server.knowledge.app.assigned_sources import handle_knowledge_source_worker_assign
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.live_chunks import LIVE_CHUNK_SQL_ALL, has_live_chunks_sql
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, turn_lease_name
from server.knowledge.store import source_retirements as queue
from server.knowledge.store import sources as store
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
from server.settings import settings
from server.workers import pass_context
from tests.integration._eventually import overrides_adopted, within_cache_life
from tests.integration._resources import unique_org

SOURCES = int(os.environ.get("LOOM_LOAD_SOURCES", "80"))
DOCUMENTS = int(os.environ.get("LOOM_LOAD_DOCUMENTS", "5"))
LEG = os.environ.get("LOOM_LOAD_LEG", "")
HOST = "host-control"
NAME = "notes"
DIGEST = "ab" * 32
POLL = {"readers": ["pages"], "profile_digests": [DIGEST]}
OPS = "knowledge.source.worker."
POLLS, WRITES = "source.worker.poll", "source.worker.write"
# The worker package's bounds: uploads a turn sends, the longest wait a refused op is
# given before it is sent once more, and what a turn keeps of its bound for its last commit.
PER_TURN, MAX_RATE_WAIT_S, COMMIT_RESERVE_S = 40, 60, 30
# What an op costs on the simulated clock in the late trust domain's test.
OP_SECONDS = 0.25
# Passes the queue is given for one visit of every entry, against the passes one sweep
# takes: a pass's scan queues entries behind the queue's cursor, which a second sweep reads.
SWEEPS = 2
# The retire drain is given SLOW times those. A pass also ends on its seconds, the scan
# after SCAN_SECONDS and the queue at three quarters of MAX_PASS_SECONDS, so a store
# that retires half a page of entries in them needs twice the passes.
SLOW = 2
# The measured legs: the copies of the removed source and of the expired one, and the
# first tenant's sources, the late tenant's and the documents each lists.
DEEP_REMOVED, DEEP_EXPIRED = 5000, 2000
# The upload-reads test: the documents other writers hold in the source's namespace, and
# the rows one upload's statements over `loom.documents` alone may read beyond its
# source's copies. A read over the namespace's document hashes is such a statement and
# reads every one of those documents.
OTHERS = int(os.environ.get("LOOM_LOAD_OTHERS", "2000"))
READ_ROWS_ROOM = 1000
BUSY = int(os.environ.get("LOOM_LOAD_BUSY", "50"))
LATE = int(os.environ.get("LOOM_LOAD_LATE", "5"))
LISTED = int(os.environ.get("LOOM_LOAD_LISTED", "200"))
STATE = "loom.code_index_state"
_STATE_COLUMNS = ["org", "namespace", "state_key", "state_value", "detail"]
_PENDING = f"startsWith(state_key, '{queue.PREFIX}') AND state_value = 'pending'"


@dataclasses.dataclass(frozen=True)
class _Source:
    org: str
    namespace: str
    subject: str
    source_id: str
    token: str


@dataclasses.dataclass
class _Report:
    """One turn: `none` (nothing was claimed), `done` (its last commit landed, `listing`
    as sent) or `stopped` (its last commit was refused; the turn ends by its age)."""

    outcome: str
    listing: str = ""
    uploaded: int = 0
    refused: bool = False
    retry_after_s: int = 0
    claim: str = ""
    remaining: int = 0
    full: bool = False


class _Refused(Exception):
    """The op's rate class refused the call, and the caller does not send it again."""


_Call = Callable[[_Source, str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _text(source: _Source, n: int) -> str:
    return f"Signal ledger of {source.namespace}, page {n}. " + "Log the lamp at dusk. " * 6


async def _turn(
    call: _Call,
    source: _Source,
    documents: int,
    *,
    clock: Callable[[], float] = time.monotonic,
    twice: bool = False,
) -> _Report:
    """One turn of `source`, whose upstream lists `documents` documents on one page. With
    `twice` a second worker of the subject claims while the turn runs, and must get none."""
    claimed = await call(source, "claim", POLL)
    if claimed["status"] != "claimed":
        return _Report("none", retry_after_s=claimed["retry_after_s"])
    report = _Report("done", "partial", claim=claimed["claim"])
    report.remaining = claimed["source"]["remaining_documents"]
    report.full = claimed["source"]["full"]
    scope = {"namespace": source.namespace, "name": NAME, "claim": report.claim}
    deadline = clock() + claimed["turn_ends_in_s"] - COMMIT_RESERVE_S
    counts = {"listed": documents, "uploaded": 0, "unchanged": 0}
    seq = itertools.count(1)
    try:
        if twice:
            assert (await call(source, "claim", POLL))["status"] == "none"
        held, after = set(), ""
        while True:
            page = await call(source, "stored", {**scope, "after": after})
            held |= {i["document_id"] for i in page["items"] if i["searchable"]}
            after = page["next"]
            if not after:
                break
        for n in range(documents):
            if f"page-{n}" in held:
                counts["unchanged"] += 1
            elif counts["uploaded"] >= PER_TURN or clock() >= deadline:
                break
            else:
                text = _text(source, n)
                upload = {
                    "document_id": f"page-{n}",
                    "revision": "r1",
                    "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "title": f"Page {n}",
                    "mime_type": "text/plain",
                    "payload": text,
                }
                put = await call(source, "put", {**scope, **upload})
                assert put["status"] == "stored", put
                counts["uploaded"] += 1
        else:
            await call(
                source, "commit", {**scope, "seq": next(seq), "checkpoint": "end", "counts": counts}
            )
            report.listing = "complete"
    except _Refused:
        report.refused = True  # the server paces the source: the next turn goes on
    report.uploaded = counts["uploaded"]
    last = {"seq": next(seq), "done": True, "listing": report.listing, "counts": counts}
    try:
        await call(source, "commit", {**scope, **last})
    except _Refused:
        report.outcome = "stopped"
    return report


class _Pace:
    """A share of a rate class's org bucket on the test's own clock. A request waits here
    first, so the server's bucket, which refills at the whole rate, never refuses it."""

    def __init__(self, limit: ratelimit.Limit, share: float = 0.9) -> None:
        self._capacity, self._rate = limit.capacity * share, limit.rate * share
        self._tokens, self._at, self._lock = self._capacity, time.monotonic(), asyncio.Lock()

    async def take(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self._tokens = min(self._capacity, self._tokens + (now - self._at) * self._rate)
                self._at = now
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                await asyncio.sleep((1 - self._tokens) / self._rate)


class _Http:
    """The turn ops over the server's HTTP transport, for one org. `paced` keeps each
    request under the org's default bucket of its class; a 429 is counted, never sent
    again. `served` holds the request id of each answered call, by op."""

    def __init__(self, base: str, client: httpx.AsyncClient, *, paced: bool = True) -> None:
        self._base, self._client = base, client
        self._pace = (
            {cls: _Pace(ratelimit.DEFAULT_ORG_LIMITS[cls]) for cls in (POLLS, WRITES)}
            if paced
            else {}
        )
        self.refused: Counter[str] = Counter()
        self.served: dict[str, list[str]] = {}

    async def __call__(self, source: _Source, op: str, body: dict[str, Any]) -> dict[str, Any]:
        cls = ratelimit.op_class_for(OPS + op)
        if self._pace:
            await self._pace[cls].take()
        answer = await self._client.post(
            f"{self._base}/v1/{OPS}{op}",
            json={"org": source.org, **body},
            headers={"Authorization": f"Bearer {source.token}"},
        )
        if answer.status_code == 429:
            self.refused[cls] += 1
            raise _Refused
        assert answer.status_code == 200, answer.text[:300]
        self.served.setdefault(op, []).append(answer.headers["X-Request-Id"])
        return dict(answer.json())


class _Sim:
    """Simulated seconds for workers that run as tasks: one runs at a time, the one whose
    time is earliest, and what it does costs the real seconds its statements took and
    the waits it is told to sit out."""

    def __init__(self) -> None:
        self.now = 0.0
        self._parked: list[tuple[float, int, asyncio.Future[None]]] = []
        self._order = itertools.count()

    def _park(self, at: float) -> asyncio.Future[None]:
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._parked, (at, next(self._order), waiter))
        return waiter

    def _wake(self) -> None:
        while self._parked:
            at, _, waiter = heapq.heappop(self._parked)
            if not waiter.done():  # a done one is the wait of a worker that was cut
                self.now = at
                waiter.set_result(None)
                return

    async def spend(self, seconds: float) -> None:
        waiter = self._park(self.now + seconds)
        self._wake()
        await waiter

    async def run(self, workers: list[Coroutine[Any, Any, None]]) -> None:
        async def enter(work: Coroutine[Any, Any, None]) -> None:
            await self._park(self.now)
            try:
                await work
            finally:
                self._wake()

        tasks = [asyncio.ensure_future(enter(work)) for work in workers]
        await asyncio.sleep(0)  # every worker is parked
        self._wake()
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()


class _InProcess:
    """The turn ops' handlers in this process, behind the buckets the transport draws
    for them, the share of the caller's trust domain among them, on `sim`'s clock. A
    refused op waits as the worker package's client does: once, for at most
    MAX_RATE_WAIT_S, and is then sent again. With `op_seconds` an op costs that many
    simulated seconds, not the real seconds its statements took: the workers then take
    the same turns in the same order on every machine."""

    _HANDLERS = {
        "claim": (turns.handle_knowledge_source_worker_claim, wire.KnowledgeSourceWorkerClaimInput),
        "stored": (
            turns.handle_knowledge_source_worker_stored,
            wire.KnowledgeSourceWorkerStoredInput,
        ),
        "put": (turns.handle_knowledge_source_worker_put, wire.KnowledgeSourceWorkerPutInput),
        "commit": (
            turns.handle_knowledge_source_worker_commit,
            wire.KnowledgeSourceWorkerCommitInput,
        ),
    }

    def __init__(self, sim: _Sim, op_seconds: float | None = None) -> None:
        self._sim, self._op_seconds = sim, op_seconds
        self.refused: Counter[str] = Counter()
        self.sent: Counter[str] = Counter()

    async def __call__(self, source: _Source, op: str, body: dict[str, Any]) -> dict[str, Any]:
        handler, model = self._HANDLERS[op]
        auth = AuthInfo(
            subject=source.subject,
            org=source.org,
            namespaces=(source.namespace,),
            roles=(Role.WRITER,),
            is_service_account=True,
        )
        for attempt in (1, 2):
            started, token = time.monotonic(), current_auth_var.set(auth)
            try:
                if op != "claim":  # a claim draws its own buckets
                    ratelimit.admit_route(
                        OPS + op,
                        source.namespace,
                        org=source.org,
                        actor=source.subject,
                        group=trust_of(source.subject),
                    )
                answer = await handler(model(org=source.org, **body))  # type: ignore[operator]
                self.sent[op] += 1
                return dict(answer.model_dump())
            except RateLimitedError as e:
                self.refused[ratelimit.op_class_for(OPS + op)] += 1
                wait = int(e.extra["retry_after_s"])
            finally:
                current_auth_var.reset(token)
                took = time.monotonic() - started
                await self._sim.spend(took if self._op_seconds is None else self._op_seconds)
            if attempt == 2 or wait > MAX_RATE_WAIT_S:
                break
            await self._sim.spend(wait)
        raise _Refused


@contextlib.asynccontextmanager
async def _in_process() -> AsyncIterator[None]:
    """The server package's own ClickHouse client, connected: handlers and the retirement
    pass run in this process against the store the server writes."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    ch = get_client()
    await ch.connect()
    try:
        yield
    finally:
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


async def _fleet(
    ch_client: Any,
    mint_test_token: Any,
    org: str,
    count: int,
    *,
    trust: str = "fleet",
    max_documents: int = 2000,
) -> list[_Source]:
    """`count` agents of `trust` in `org`, each with its home and one source assigned to
    it there by the host."""
    agents = [(f"{trust}-a{n:05d}", f"sa:{trust}:a{n:05d}") for n in range(count)]
    ch_client.insert(
        "loom.namespaces",
        [[org, home, subject, [f"machine:{trust}"]] for home, subject in agents],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, home, subject, "admin", subject, 1] for home, subject in agents],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = AuthInfo(
        subject=HOST, org=org, namespaces=("*",), roles=(Role.ADMIN,), is_service_account=True
    )
    token = current_auth_var.set(host)
    try:
        made = []
        for start in range(0, count, 8):
            made += await asyncio.gather(
                *(
                    handle_knowledge_source_worker_assign(
                        KnowledgeSourceWorkerAssignInput(
                            org=org,
                            namespace=home,
                            name=NAME,
                            worker_subject=subject,
                            reader="pages",
                            ref=f"{home}-1",
                            generation=1,
                            profile_digest=DIGEST,
                            selection="listed",
                            changed_since=True,
                            items=[{"id": "space"}],
                            max_documents=max_documents,
                        )
                    )
                    for home, subject in agents[start : start + 8]
                )
            )
    finally:
        current_auth_var.reset(token)
    return [
        _Source(
            org,
            home,
            subject,
            answer.source_id,
            mint_test_token(
                org=org, namespaces=[home], roles=["writer"], subject=subject, ttl_seconds=86_400
            ),
        )
        for (home, subject), answer in zip(agents, made, strict=True)
    ]


async def _import(call: _Call, sources: list[_Source], documents: int, **how: Any) -> list[_Report]:
    """One turn of every source, eight in flight."""
    gate = asyncio.Semaphore(8)

    async def one(source: _Source) -> _Report:
        async with gate:
            return await _turn(call, source, documents, **how)

    return list(await asyncio.gather(*(one(source) for source in sources)))


def _copies(ch_client: Any, org: str) -> tuple[int, int]:
    """The live copies the sync wrote in `org`, and how many of them can be searched."""
    searchable = has_live_chunks_sql("org = {org:String}", LIVE_CHUNK_SQL_ALL)
    (row,) = ch_client.query(
        f"SELECT count(), countIf({searchable}) FROM loom.documents FINAL "
        "WHERE org = {org:String} AND actor = {actor:String} AND superseded_at IS NULL",
        parameters={"org": org, "actor": SYNC_WORKER_ACTOR},
    ).result_rows
    return int(row[0]), int(row[1])


def _live(ch_client: Any, org: str) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """The (namespace, address) pairs of `org` that hold a live document, and those that
    hold a live chunk, whoever wrote them."""
    held = []
    for table, live in (
        ("loom.documents FINAL", "superseded_at IS NULL"),
        ("loom.chunks", LIVE_CHUNK_SQL_ALL),
    ):
        rows = ch_client.query(
            f"SELECT DISTINCT namespace, source_uri FROM {table} "
            f"WHERE org = {{org:String}} AND {live}",
            parameters={"org": org},
        ).result_rows
        held.append({(str(row[0]), str(row[1])) for row in rows})
    return held[0], held[1]


async def _members_own(
    base: str, client: httpx.AsyncClient, mint_test_token: Any, source: _Source
) -> set[tuple[str, str]]:
    """Two documents a member of the source's home adds there through `knowledge.add`:
    one at an address inside the source's key range and one outside it. Their
    (namespace, address) pairs."""
    member = mint_test_token(
        org=source.org, namespaces=[source.namespace], roles=["writer"], subject="wes"
    )
    at = {"org": source.org, "namespace": source.namespace}
    own = (assigned_uri(source.source_id, "members-own"), "ledgers/signal.md")
    for uri in own:
        added = await client.post(
            f"{base}/v1/knowledge.add",
            json={**at, "source_uri": uri, "content": "My own signal ledger: the lamp at dusk."},
            headers={"Authorization": f"Bearer {member}"},
        )
        assert added.status_code == 200, added.text[:300]
    return {(source.namespace, uri) for uri in own}


def _found(base: str, mint_test_token: Any, source: _Source) -> set[str]:
    """The addresses a reader of the source's namespace finds its documents at."""
    reader = mint_test_token(
        org=source.org, namespaces=[source.namespace], roles=["viewer"], subject="vera"
    )
    found = httpx.post(
        f"{base}/v1/knowledge.search",
        json={
            "org": source.org,
            "namespace": source.namespace,
            "query": "signal ledger lamp at dusk",
            "top_k": 50,
        },
        headers={"Authorization": f"Bearer {reader}"},
        timeout=30,
    )
    assert found.status_code == 200, found.text[:300]
    return {hit["source_uri"] for hit in found.json()["results"]}


def _rewritten(
    ch_client: Any, org: str, where: str, change: Callable[[dict[str, Any]], Any]
) -> int:
    """Write the state rows of `org` that `where` selects again, each with `change`
    applied to its detail; how many."""
    rows = ch_client.query(
        f"SELECT namespace, state_key, state_value, detail FROM {STATE} FINAL "
        f"WHERE org = {{org:String}} AND {where}",
        parameters={"org": org},
    ).result_rows
    again = []
    for namespace, key, value, detail in rows:
        changed = json.loads(detail)
        change(changed)
        again.append([org, namespace, key, value, json.dumps(changed, sort_keys=True)])
    if again:
        ch_client.insert(STATE, again, column_names=_STATE_COLUMNS)
    return len(again)


def _unverified(ch_client: Any, org: str) -> int:
    """Every source of `org` as left by a worker whose last turn ended an hour past the
    copy age bound."""
    bound = int(settings.knowledge_source_worker_copy_max_age_seconds) + 3600
    at = (datetime.now(UTC) - timedelta(seconds=bound)).replace(microsecond=0).isoformat()
    return _rewritten(
        ch_client,
        org,
        f"state_key = 'knowledge_source:{NAME}'",
        lambda detail: detail.update(verified_at=at, turn_ended_at=at),
    )


def _aged(ch_client: Any, org: str) -> int:
    """Every pending retirement entry of `org` as queued long enough ago that no upload
    sent before it can still land."""
    bound = settings.knowledge_source_sync_max_pass_seconds + cleanup.CLEAR_MARGIN_SECONDS
    at = (datetime.now(UTC) - timedelta(seconds=bound + 60)).replace(microsecond=0).isoformat()
    return _rewritten(ch_client, org, _PENDING, lambda detail: detail.update(queued_at=at))


def _entries(ch_client: Any, org: str) -> int:
    (row,) = ch_client.query(
        f"SELECT count() FROM {STATE} FINAL WHERE org = {{org:String}} AND {_PENDING}",
        parameters={"org": org},
    ).result_rows
    return int(row[0])


@contextlib.contextmanager
def _only(org: str) -> Iterator[None]:
    """The retirement worker's two discoveries as they read with `org` alone in the
    store: the queue and the registry are shared with every other test's rows, and a
    pass that took another test's entry would hold that source's turn lease."""
    queued, assigned = cleanup.queue.page, cleanup.store.assigned_sources_page
    first = (hashlib.sha256(org.encode()).hexdigest().upper(), "", "")

    async def own_entries(after: tuple[str, str]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        while len(rows) < queue.PAGE_SIZE:
            page = await queued(after)
            rows += [row for row in page if row["org"] == org]
            if len(page) < queue.PAGE_SIZE:
                break
            after = (page[-1]["state_key"], page[-1]["org_cursor"])
        return rows[: queue.PAGE_SIZE]

    async def own_sources(after: tuple[str, str, str]) -> list[Any]:
        return [row for row in await assigned(max(after, first)) if row.org == org]

    with (
        mock.patch.object(cleanup.queue, "page", own_entries),
        mock.patch.object(cleanup.store, "assigned_sources_page", own_sources),
    ):
        yield


async def _passes(org: str, done: Callable[[], bool], most: int) -> list[float]:
    """Passes of the retirement worker over `org` until `done()`, `most` at most, each
    resuming from the cursor the one before left; the seconds each took."""
    took: list[float] = []
    cursor = ""
    with _only(org):
        while not done() and len(took) < most:
            started = time.monotonic()
            with pass_context.ensure_pass(cleanup.WORKER) as ctx:
                ctx.resume_cursor, ctx.cursor = cursor, cursor
                await cleanup.run_once()
                cursor = ctx.cursor
            took.append(round(time.monotonic() - started, 2))
    return took


def _peaks(ch_client: Any, since: datetime, where: str, **parameters: Any) -> dict[str, int]:
    """The reads finished since `since` that `where` selects, from `system.query_log`:
    how many, and the largest rows, bytes and memory among them, each over all of them.
    These do not depend on the machine's load."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    (row,) = ch_client.query(
        "SELECT count(), max(read_rows), max(read_bytes), max(memory_usage) FROM system.query_log "
        "WHERE type = 'QueryFinish' AND query_kind = 'Select' "
        "AND NOT has(tables, 'system.query_log') "  # a read of this log quotes `where`
        f"AND event_time >= {{since:DateTime}} AND {where}",
        parameters={"since": since.replace(tzinfo=None, microsecond=0), **parameters},
    ).result_rows
    names = ("statements", "read_rows", "read_bytes", "memory_usage")
    return dict(zip(names, map(int, row), strict=True))


# A claim's reads carry the op's name and name the org. A retirement pass is private
# and tags no statement: its two discoveries, the queue's page and the scan's, are the
# reads that order by `org_cursor`, and both read every org's rows.
_CLAIM_READS = "startsWith(log_comment, 'knowledge.source.worker.claim ') AND position(query, {org:String}) > 0"
_DISCOVERY_READS = "position(query, 'org_cursor') > 0"


def _suite_key() -> dict[str, str]:
    """The headers of a call no minted token is for: the key the suite runs with."""
    key = os.environ.get("LOOM_API_KEY")
    return {"Authorization": f"Bearer {key}"} if key else {}


def _say(test: str, **measured: Any) -> None:
    print(f"\ndocument-worker-load {json.dumps({'test': test, **measured}, sort_keys=True)}")


@pytest.mark.slow
@pytest.mark.asyncio
async def test_every_source_imports_expires_and_imports_again(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source's first turn does not import its documents, a second claim of
    a source in its turn is answered one, a poll is refused, a copy or a chunk of one
    survives its source's expiry, a member's own document inside or outside a source's
    key range does not, a member's document inside an expired source's key range is
    found before that source's next turn ends without an error or is not found after
    it, a drain of the queue needs more passes than it is given or a pass outruns its
    bound, or an expired source's next turn is not a full import."""
    if "LOOM_LOAD_SOURCES" not in os.environ:
        # At one page of the queue or less no drain reads a second page across passes.
        assert SOURCES > queue.PAGE_SIZE
    org = worker_source_org(unique_org("worker-load"))
    since = datetime.now(UTC)
    total = SOURCES * DOCUMENTS
    # One sweep: a page of entries a pass, and the pass that finds the queue's end.
    most = SWEEPS * (math.ceil(SOURCES / queue.PAGE_SIZE) + 1)
    most_retiring = SLOW * most
    async with _in_process(), httpx.AsyncClient(timeout=120) as client:
        sources = await _fleet(ch_client, mint_test_token, org, SOURCES)
        call = _Http(control_plane_url, client)
        sample = sources[:: max(1, SOURCES // 4)]

        started = time.monotonic()
        first = await _import(call, sources, DOCUMENTS, twice=True)
        first_s = round(time.monotonic() - started, 1)
        assert Counter((r.outcome, r.listing, r.uploaded) for r in first) == {
            ("done", "complete", DOCUMENTS): SOURCES
        }
        assert _copies(ch_client, org) == (total, total)
        for source in sample:
            assert len(_found(control_plane_url, mint_test_token, source)) == min(DOCUMENTS, 50)

        # A member's own documents in each sampled home, which no expiry may take.
        own: set[tuple[str, str]] = set()
        for source in sample:
            own |= await _members_own(control_plane_url, client, mint_test_token, source)

        # Nobody verified any source within the bound: the scan queues each, and the
        # queue retires its copies and nothing else.
        assert _unverified(ch_client, org) == SOURCES
        retired = await _passes(org, lambda: _copies(ch_client, org)[0] == 0, most_retiring)
        assert _copies(ch_client, org) == (0, 0), retired
        assert _live(ch_client, org) == (own, own)
        assert _entries(ch_client, org) == SOURCES
        # A member's document inside an expired source's key range is stored (`_live`
        # above) and not found until the source's next turn ends without an error.
        for source in sample:
            assert await within_cache_life(
                lambda source=source: (  # type: ignore[misc]
                    _found(control_plane_url, mint_test_token, source) == {"ledgers/signal.md"}
                )
            )
        waits = await _turn(call, sources[0], DOCUMENTS)
        assert waits.outcome == "none"  # no turn while an upload may still be in flight

        # Past the entries' age the queue clears them, and the next turn of each source
        # is a full import.
        assert _aged(ch_client, org) == SOURCES
        cleared = await _passes(org, lambda: _entries(ch_client, org) == 0, most)
        assert _entries(ch_client, org) == 0, cleared
        assert max(retired + cleared) <= cleanup.MAX_PASS_SECONDS

        started = time.monotonic()
        again = await _import(call, sources, DOCUMENTS)
        again_s = round(time.monotonic() - started, 1)
        assert Counter((r.outcome, r.listing, r.uploaded, r.full, r.remaining) for r in again) == {
            ("done", "complete", DOCUMENTS, True, 2000): SOURCES
        }
        assert _copies(ch_client, org) == (total, total)
        for source in sample:  # its copies beside the member's two documents
            assert await within_cache_life(
                lambda source=source: (  # type: ignore[misc]
                    len(_found(control_plane_url, mint_test_token, source))
                    == min(DOCUMENTS + 2, 50)
                )
            )
        assert not call.refused, call.refused
    _say(
        "import-expire-import",
        sources=SOURCES,
        documents=DOCUMENTS,
        first_import_s=first_s,
        second_import_s=again_s,
        refused=dict(call.refused),
        retire_passes=len(retired),
        retire_passes_allowed=most_retiring,
        clear_passes=len(cleared),
        clear_passes_allowed=most,
        longest_pass_s=max(retired + cleared),
        claim_reads=_peaks(ch_client, since, _CLAIM_READS, org=org),
        discovery_reads=_peaks(ch_client, since, _DISCOVERY_READS),
    )


@pytest.mark.asyncio
async def test_a_small_org_is_not_starved_by_a_large_one(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source of the small org is refused or is not searchable after its
    first turn while the large org's write bucket refuses the large org's sources."""
    large = worker_source_org(unique_org("worker-load-large"))
    small = worker_source_org(unique_org("worker-load-small"))
    lowered = {"org": large, "op_class": WRITES}
    async with _in_process(), httpx.AsyncClient(timeout=120) as client:
        many = await _fleet(ch_client, mint_test_token, large, 12)
        few = await _fleet(ch_client, mint_test_token, small, 3)
        # The large org's bucket as an operator lowers it, so a few turns empty it and
        # no token is back before the test ends.
        admin = f"{control_plane_url}/v1/admin/ratelimit.set"
        made = await client.post(
            admin, json={**lowered, "capacity": 20, "rate": 0.001}, headers=_suite_key()
        )
        assert made.status_code == 200, made.text[:300]
        await overrides_adopted()
        try:
            crowd = _Http(control_plane_url, client, paced=False)
            busy = await _import(crowd, many, DOCUMENTS)
            assert crowd.refused[WRITES] and any(r.refused for r in busy)

            own = _Http(control_plane_url, client)
            ours = await _import(own, few, DOCUMENTS)
            assert not own.refused, own.refused
            assert [(r.outcome, r.listing, r.uploaded) for r in ours] == [
                ("done", "complete", DOCUMENTS)
            ] * len(few)
            assert _copies(ch_client, small) == (len(few) * DOCUMENTS,) * 2
            for source in few:
                assert len(_found(control_plane_url, mint_test_token, source)) == min(DOCUMENTS, 50)
            # The large org is refused still: the small one imported beside an empty bucket.
            with pytest.raises(_Refused):
                await crowd(
                    many[0],
                    "commit",
                    {"namespace": many[0].namespace, "name": NAME, "claim": "w1.1.none", "seq": 1},
                )
        finally:
            await client.post(admin, json={**lowered, "clear": True}, headers=_suite_key())


async def _seeded(source: _Source, copies: int) -> None:
    """`copies` copies of `source` as its sync writes them: the sync's own documents at
    the source's addresses, with their chunks."""
    with pipeline_actor(SYNC_WORKER_ACTOR):
        for start in range(0, copies, 500):
            await writes.handle_knowledge_bulk_add(
                KnowledgeBulkAddInput(
                    org=source.org,
                    namespace=source.namespace,
                    entries=[
                        {
                            "source_uri": assigned_uri(source.source_id, f"page-{n}"),
                            "content": _text(source, n),
                            "title": f"Page {n}",
                        }
                        for n in range(start, min(copies, start + 500))
                    ],
                    source_class="imported",
                )
            )
    assert await store.count_assigned_copies(source.org, source.namespace, source.source_id) == (
        copies
    )


async def _others_wrote(source: _Source, documents: int) -> None:
    """`documents` documents a member of the source's home adds there, each with its
    chunk, at addresses outside the source's key range."""
    member = AuthInfo(
        subject="wes",
        org=source.org,
        namespaces=(source.namespace,),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    token = current_auth_var.set(member)
    try:
        for start in range(0, documents, 500):
            await writes.handle_knowledge_bulk_add(
                KnowledgeBulkAddInput(
                    org=source.org,
                    namespace=source.namespace,
                    entries=[
                        {
                            "source_uri": f"ledgers/signal-{n}.md",
                            "content": _text(source, n),
                            "title": f"Ledger {n}",
                        }
                        for n in range(start, min(documents, start + 500))
                    ],
                )
            )
    finally:
        current_auth_var.reset(token)


def _upload_reads(ch_client: Any, since: datetime, requests: list[str]) -> dict[str, int]:
    """The reads of the uploads `requests` names by request id, from `system.query_log`:
    how many uploads read, and the most statements, the most rows and the most rows read
    by statements over `loom.documents` alone that one upload ran, each summed over that
    upload's reads. A statement that reads `loom.documents` and another table counts in
    the rows and not in the last figure."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    (row,) = ch_client.query(
        "SELECT count(), max(statements), max(every_row), max(document_rows) FROM ("
        "SELECT count() AS statements, sum(read_rows) AS every_row, "
        "sumIf(read_rows, tables = ['loom.documents']) AS document_rows FROM system.query_log "
        "WHERE type = 'QueryFinish' AND query_kind = 'Select' "
        "AND event_time >= {since:DateTime} "
        "AND startsWith(log_comment, {op:String}) "
        "AND splitByChar(' ', log_comment)[2] IN {requests:Array(String)} "
        "GROUP BY splitByChar(' ', log_comment)[2])",
        parameters={
            "since": since.replace(tzinfo=None, microsecond=0),
            "op": f"{OPS}put ",
            "requests": requests,
        },
    ).result_rows
    names = ("uploads", "statements", "read_rows", "document_rows")
    return dict(zip(names, map(int, row), strict=True))


@pytest.mark.asyncio
async def test_a_puts_read_rows_do_not_grow_with_the_namespace(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the statements of one upload that read `loom.documents` alone read more
    rows than the source's copies plus READ_ROWS_ROOM while other writers hold OTHERS
    documents in its namespace. The bound is on those statements: a point read of
    `loom.chunks` reads one granule of a merged part, the neighbours' chunks included,
    whatever the namespace holds, so the rows of a whole upload are printed and not
    bounded."""
    org = worker_source_org(unique_org("worker-load-shared"))
    async with _in_process(), httpx.AsyncClient(timeout=120) as client:
        (source,) = await _fleet(ch_client, mint_test_token, org, 1)
        await _others_wrote(source, OTHERS)
        since = datetime.now(UTC)
        call = _Http(control_plane_url, client)
        report = await _turn(call, source, PER_TURN)
        assert report.uploaded == PER_TURN
        assert _copies(ch_client, org) == (PER_TURN, PER_TURN)
    reads = _upload_reads(ch_client, since, call.served["put"])
    _say("upload-reads", others=OTHERS, **reads)
    assert reads["uploads"] == PER_TURN
    assert reads["document_rows"] <= PER_TURN + READ_ROWS_ROOM, reads


@pytest.mark.skipif(LEG != "deep", reason="a measured leg: LOOM_LOAD_LEG=deep runs it")
@pytest.mark.asyncio
async def test_deep_sources_retire_inside_the_request_and_the_pass(
    mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Measures the removal of a source of DEEP_REMOVED copies and the expiry of one of
    DEEP_EXPIRED: the seconds of each tombstone page, the copies live when `remove`
    answers, and the passes the queue needs."""
    org = worker_source_org(unique_org("worker-load-deep"))
    since = datetime.now(UTC)
    pages: list[tuple[int, float]] = []
    listed = cleanup.retire_listed

    async def timed(item: Any, uris: list[str], **kw: Any) -> None:
        started = time.monotonic()
        await listed(item, uris, **kw)
        pages.append((len(uris), round(time.monotonic() - started, 2)))

    async with _in_process():
        removed, expired = await _fleet(
            ch_client, mint_test_token, org, 2, max_documents=DEEP_REMOVED
        )
        await _seeded(removed, DEEP_REMOVED)
        await _seeded(expired, DEEP_EXPIRED)
        host = AuthInfo(
            subject=HOST, org=org, namespaces=("*",), roles=(Role.ADMIN,), is_service_account=True
        )
        with mock.patch.object(cleanup, "retire_listed", timed):
            token = current_auth_var.set(host)
            started = time.monotonic()
            try:
                answer = await source_ops.handle_knowledge_source_remove(
                    KnowledgeSourceRemoveInput(
                        org=org, namespace=removed.namespace, name=NAME, confirm=NAME
                    )
                )
            finally:
                current_auth_var.reset(token)
            remove_s, in_request = round(time.monotonic() - started, 2), len(pages)
            after_remove = await _passes(
                org, lambda: _copies(ch_client, org)[0] == DEEP_EXPIRED, 20
            )
            in_passes = len(pages)
            _unverified(ch_client, org)
            after_expiry = await _passes(org, lambda: _copies(ch_client, org)[0] == 0, 20)
        assert _copies(ch_client, org) == (0, 0)
    _say(
        "deep",
        remove_s=remove_s,
        remove_pages=pages[:in_request],
        copies_live_after_remove=answer.documents_pending,
        passes_after_remove=after_remove,
        pages_after_remove=pages[in_request:in_passes],
        expiry_pages=pages[in_passes:],
        expiry_passes=after_expiry,
        discovery_reads=_peaks(ch_client, since, _DISCOVERY_READS),
    )


async def _saturated(
    monkeypatch: pytest.MonkeyPatch,
    tenants: list[list[_Source]],
    documents: int,
    limit: ratelimit.Limit,
    op_seconds: float | None = None,
    stop_s: float = 0,
) -> dict[str, Any]:
    """Import every source of `tenants` through the handlers in this process on a
    simulated clock, the org's write bucket at `limit`, an op costing its real seconds
    or `op_seconds` (`_InProcess`). Fails after `stop_s` real seconds, when set, with
    the turns taken so far: a source that never ends would run to the job's limit and
    report nothing. The first tenant starts at once,
    each later one when a write was first refused, or when a source of the first ended
    with none refused. A worker claims again at once after
    a turn and after the wait a claim that answers none names; a turn whose last commit
    was refused keeps its lease for the turn's bound, which the lease store counts on
    its own clock, so the worker gives it up when that bound has passed here."""
    sim = _Sim()
    base = datetime.now(UTC)
    limiter = ratelimit.Limiter(clock=lambda: sim.now)
    limiter.set_org_limit(tenants[0][0].org, WRITES, limit)
    monkeypatch.setattr(ratelimit, "_limiter", limiter)
    monkeypatch.setattr(turns, "utc_now", lambda: base + timedelta(seconds=sim.now))
    call = _InProcess(sim, op_seconds)
    turns_by: Counter[str] = Counter()
    started: dict[int, float] = {}
    ended: dict[int, float] = {}
    bound = int(settings.knowledge_source_sync_max_pass_seconds)

    async def worker(tenant: int, source: _Source) -> None:
        while tenant and not call.refused[WRITES] and 0 not in ended:
            await sim.spend(1.0)
        started.setdefault(tenant, sim.now)
        held: tuple[float, str] | None = None
        while True:
            if held is not None and sim.now >= held[0]:
                await store.release_turn(
                    turn_lease_name(source.org, source.namespace, NAME), turns._holder(held[1])
                )
                held = None
            at = sim.now
            report = await _turn(call, source, documents, clock=lambda: sim.now)
            if report.outcome == "none":
                turns_by["none"] += 1
                await sim.spend(report.retry_after_s)
                continue
            if report.outcome == "stopped":
                held = (at + bound, report.claim)
            turns_by[
                f"{report.outcome}:{report.listing}:{'refused' if report.refused else 'free'}"
            ] += 1
            if report.outcome == "done" and report.listing == "complete":
                ended[tenant] = sim.now
                return

    real = time.monotonic()
    workers = [worker(n, source) for n, tenant in enumerate(tenants) for source in tenant]
    try:
        await asyncio.wait_for(sim.run(workers), stop_s or None)
    except TimeoutError:
        pytest.fail(
            f"cut after {stop_s} real seconds: turns {dict(turns_by)}, refused {dict(call.refused)}"
        )
    return {
        "sources": [len(tenant) for tenant in tenants],
        "documents": documents,
        "org_write_limit": dataclasses.asdict(limit),
        "simulated_s": {n: round(ended[n] - started[n]) for n in sorted(ended)},
        "started_at_s": {n: round(started[n]) for n in sorted(started)},
        "turns": dict(turns_by),
        "sent": dict(call.sent),
        "refused": dict(call.refused),
        "real_s": round(time.monotonic() - real),
    }


async def _late_beside_busy(
    monkeypatch: pytest.MonkeyPatch,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    *,
    busy: int,
    late: int,
    listed: int,
    op_seconds: float | None = None,
    stop_s: float = 0,
) -> dict[str, Any]:
    """`late` sources of one trust domain, each of `listed` documents, imported alone
    and then, in a second org, beside `busy` sources of another domain that start first
    and empty the org's write bucket, which is a hundredth of the default in both runs.
    What each run measured, and `late_ratio`: the late domain's simulated seconds
    beside the busy one over its seconds alone. Fails when a source does not end `ok`,
    or when a run is still going after `stop_s` real seconds, when set."""
    limit = ratelimit.DEFAULT_ORG_LIMITS[WRITES]
    scaled = ratelimit.Limit(capacity=limit.capacity / 100, rate=limit.rate / 100)
    alone = worker_source_org(unique_org("worker-load-alone"))
    org = worker_source_org(unique_org("worker-load-busy"))
    async with _in_process():
        only = await _fleet(ch_client, mint_test_token, alone, late, trust="late")
        measured: dict[str, Any] = {
            "alone": await _saturated(monkeypatch, [only], listed, scaled, op_seconds, stop_s)
        }
        assert _copies(ch_client, alone) == (late * listed,) * 2
        tenants = [
            await _fleet(ch_client, mint_test_token, org, busy),
            await _fleet(ch_client, mint_test_token, org, late, trust="late"),
        ]
        measured["together"] = await _saturated(
            monkeypatch, tenants, listed, scaled, op_seconds, stop_s
        )
        assert _copies(ch_client, org) == ((busy + late) * listed,) * 2
        states = ch_client.query(
            f"SELECT JSONExtractString(detail, 'status') FROM {STATE} FINAL "
            "WHERE org = {org:String} AND state_key = {key:String}",
            parameters={"org": org, "key": f"knowledge_source:{NAME}"},
        ).result_rows
        assert [row[0] for row in states] == ["ok"] * (busy + late)
    together, by_itself = (
        measured["together"]["simulated_s"][1],
        measured["alone"]["simulated_s"][0],
    )
    measured["late_ratio"] = round(together / max(1, by_itself), 2)
    return measured


@pytest.mark.slow
@pytest.mark.asyncio
async def test_a_late_trust_domain_gets_its_share_at_ci_size(
    mint_test_token: Any, ch_client: Any, worker_source_org: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when two sources of a trust domain that start once the org's write bucket
    is empty take three times as long beside eighteen sources of another domain as they
    take alone, or more, or when a source does not end `ok`, in either run within 600
    real seconds. With the org's bucket alone between them the two are two of twenty
    equal contenders. Each op costs OP_SECONDS on the simulated clock, so which worker
    a refusal ends, and with it both times, is the same on every machine."""
    measured = await _late_beside_busy(
        monkeypatch,
        mint_test_token,
        ch_client,
        worker_source_org,
        busy=18,
        late=2,
        listed=10,
        op_seconds=OP_SECONDS,
        stop_s=600,
    )
    _say("late-trust-domain", **measured)
    assert measured["late_ratio"] < 3, measured


@pytest.mark.skipif(LEG != "saturation", reason="a measured leg: LOOM_LOAD_LEG=saturation runs it")
@pytest.mark.asyncio
async def test_a_saturated_org_bucket_ends_every_import(
    mint_test_token: Any, ch_client: Any, worker_source_org: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measures BUSY sources of LISTED documents against an org write bucket a hundredth
    of the default, beside LATE sources of a second trust domain that start once the
    bucket is empty, and those alone. Fails when a source does not end `ok`."""
    measured = await _late_beside_busy(
        monkeypatch,
        mint_test_token,
        ch_client,
        worker_source_org,
        busy=BUSY,
        late=LATE,
        listed=LISTED,
    )
    _say("saturation", **measured)
