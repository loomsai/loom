"""What the block of a document read at a past time or by revision states: whether the
instant it names is settled, whether a delete in the second asked decides the answer,
and whether a search left out a document it could return because its passages of then
are stored under another embedding model. A document read leaves no such ingestion
out: it serves each one live then under whichever model stores it. A read by revision
answers today's description beside today's title, and the block says so.

The cases that read the ingestions under another model run the statements on
clickhouse-local against the real `loom.chunks` and `loom.chunk_supersessions`; they
skip without the `clickhouse` binary.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.datetimes import utc_now
from server.core.past_time import KIND_LEVELS, record_bound_ns, settle_seconds
from server.knowledge.api.models_knowledge import (
    KnowledgeDeleteInput,
    KnowledgeGetInput,
    KnowledgeGetOutput,
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
)
from server.knowledge.app import document_reads, lexical_leg, past_time, writes
from server.knowledge.app import knowledge_search as live
from server.knowledge.app.search import ChunkHit
from server.knowledge.store import chunks as chunks_store
from server.knowledge.store import datasets as datasets_store
from server.knowledge.store import documents as documents_store
from server.knowledge.store import past_time as past_store
from server.knowledge.store.documents import DocumentRow, RevisionHead
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.withheld_copies import withhold

ORG, NS, URI = "acme", "team", "notes/plan.md"
TODAYS, EARLIER = "model-now", "model-before"
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """The time a read takes as now, held still, in a namespace that stores ingestions
    older than any time asked, with no retention window, imported document, erasure,
    restore or withheld copy."""
    held = utc_now()
    monkeypatch.setattr(past_time, "utc_now", lambda: held)
    monkeypatch.setattr(past_time, "namespace_retention_days", AsyncMock(return_value=0))
    monkeypatch.setattr(past_store, "holds_imported", AsyncMock(return_value=False))
    monkeypatch.setattr(past_time.ledger_reads, "unfinished_reaching", AsyncMock(return_value=[]))
    monkeypatch.setattr(past_store, "retained_from", AsyncMock(return_value=1))
    monkeypatch.setattr(past_store, "restores_after", AsyncMock(return_value=[]))
    monkeypatch.setattr(past_store, "retirements", AsyncMock(return_value={}))
    monkeypatch.setattr(past_store, "retired_in_second", AsyncMock(return_value=0))
    return held


def _stamp(now: datetime, seconds_ago: float) -> int:
    return record_bound_ns(now - timedelta(seconds=seconds_ago))


def _head(
    now: datetime, version: int, revision: int, content: str = "text", **over: Any
) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        doc_id="doc-1",
        content=content,
        version=version,
        ingested_at=now,
        revision=revision,
        **over,
    )


def _passage(now: datetime, version: int, revision: int) -> dict[str, Any]:
    return {
        "chunk_idx": 0,
        "content": "text",
        "chunk_metadata": f'{{"revision": {revision}}}',
        "doc_version": version,
        "ingested_at": now,
        "user_id": "-",
        "hidden_reason": "",
        "hidden": 0,
    }


def _revisions(
    now: datetime, monkeypatch: pytest.MonkeyPatch, seconds_ago: float, **head: Any
) -> DocumentRow:
    """A document at revision 2 whose revision 1 was ingested `seconds_ago`; the head
    row carries `head`."""
    stamp = _stamp(now, seconds_ago)
    row = _head(now, stamp + 1, revision=2, **head)
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=row))
    monkeypatch.setattr(
        past_store, "passages_of_revision", AsyncMock(return_value=[_passage(now, stamp, 1)])
    )
    return row


async def _by_revision(revision: int) -> KnowledgeGetOutput:
    return await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, revision=revision)
    )


@pytest.mark.parametrize(
    ("seconds_ago", "settled"),
    [(1.0, False), (settle_seconds() + 60, True)],
    ids=["inside the settle window", "older than the settle window"],
)
async def test_a_read_by_revision_is_pending_while_its_ingestion_may_still_land(
    now: datetime, monkeypatch: pytest.MonkeyPatch, seconds_ago: float, settled: bool
) -> None:
    """Fails when the block of a read by revision calls the ingestion's stamp settled
    inside the settle window, or lists `pending` for one older than the window: the
    head revision (answered whole) and an earlier one (answered as passages) alike."""
    _revisions(now, monkeypatch, seconds_ago)
    for revision, level in ((2, "exact"), (1, "identified")):
        got = await _by_revision(revision)
        block = got.history_coverage
        assert block is not None and (got.found, got.as_recorded) == (True, level)
        assert block.precision.settled is settled
        assert ("pending" in [g.reason for g in block.gaps]) is not settled


async def test_a_read_by_revision_serves_properties_only_with_the_text(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the `exact` answer drops the properties of the text it returns, or an
    `identified` answer, which returns passages and no text, serves today's."""
    _revisions(
        now, monkeypatch, settle_seconds() + 60, content="---\nstatus: accepted\n---\n# Plan\n"
    )
    served = {}
    for revision in (2, 1):
        got = await _by_revision(revision)
        served[got.as_recorded] = got.properties
    assert served == {"exact": {"status": "accepted"}, "identified": None}


async def test_a_read_by_revision_answers_todays_description(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read by revision answers today's title without today's description,
    whether it answers the head revision whole or an earlier one as passages; when the
    block of passages does not name the description among today's or in the level's
    reason; or when a document deleted since answers either, or its block names either."""
    described = "How the team rolls back a release."
    head = _revisions(now, monkeypatch, 60.0, title="Rollback", description=described)
    whole, passages = await _by_revision(2), await _by_revision(1)
    for got, level in ((whole, "exact"), (passages, "identified")):
        assert (got.as_recorded, got.title, got.description) == (level, "Rollback", described)
    block = passages.history_coverage
    assert block is not None and "description" in block.todays
    assert "description" in str(block.kinds[0].reason)
    deleted = head.model_copy(update={"superseded_at": now})
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=deleted))
    got = await _by_revision(1)
    assert (got.found, got.since, got.title, got.description) == (True, "deleted", None, None)
    block = got.history_coverage
    assert block is not None and block.todays == ["access"]
    assert "title" not in str(block.kinds[0].reason) and "title" not in block.summary.lower()


async def test_a_read_that_finds_no_passages_names_only_access_as_todays(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an answer that holds no document, a revision with no passages, names
    the title, description or tags as today's in its block or its summary."""
    _revisions(now, monkeypatch, 60.0, title="Rollback", description="How to roll back.")
    monkeypatch.setattr(past_store, "passages_of_revision", AsyncMock(return_value=[]))
    got = await _by_revision(1)
    block = got.history_coverage
    assert got.found is False and block is not None and block.todays == ["access"]
    assert "title" not in block.summary.lower()


@pytest.mark.parametrize(
    ("asked_ms", "flagged"),
    [(700, False), (200, True)],
    ids=["at or after the delete's stamp", "earlier in the delete's second"],
)
async def test_a_delete_in_the_second_asked_is_flagged_when_the_second_decides(
    now: datetime, monkeypatch: pytest.MonkeyPatch, asked_ms: int, flagged: bool
) -> None:
    """`knowledge.delete` writes the row the read judges: it carries the delete's own
    stamp, in nanoseconds. Fails when a read at or after that stamp lists
    `below_precision` (the stamp says the document was deleted by then), or when a read
    earlier in that second, which only the retirement's second answers, does not."""
    second = now.replace(microsecond=0)
    clock = record_bound_ns(second + timedelta(milliseconds=500)) - 500
    monkeypatch.setattr(documents_store.time, "time_ns", lambda: clock)
    live_row = _head(now, _stamp(now, 3600), revision=1)
    written: list[dict[str, Any]] = []

    async def insert_one(row: Any, **_: Any) -> None:
        written.append(dict(row))

    monkeypatch.setattr(chunks_store, "count_active_for_doc", AsyncMock(return_value=1))
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=live_row))
    monkeypatch.setattr(documents_store, "insert_one", insert_one)
    monkeypatch.setattr(writes, "_retire_late_chunks", AsyncMock(return_value={}))
    monkeypatch.setattr(datasets_store, "forget_published", AsyncMock())
    out = await writes.handle_knowledge_delete(
        KnowledgeDeleteInput(org=ORG, namespace=NS, source_uri=URI)
    )
    (row,) = written
    deleted = documents_store._hydrate(row)
    assert out.deleted and deleted.superseded_at is not None and deleted.version == clock

    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=deleted))
    monkeypatch.setattr(past_time, "get_embedder", lambda: SimpleNamespace(model_name=TODAYS))
    # The delete retired every ingestion in that second: none is live at a time in it.
    monkeypatch.setattr(past_store, "passages_at", AsyncMock(return_value=[]))
    monkeypatch.setattr(past_store, "retired_in_second", AsyncMock(return_value=1))
    got = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(
            org=ORG,
            namespace=NS,
            source_uri=URI,
            known_as_of=second + timedelta(milliseconds=asked_ms),
        )
    )
    assert got.found is False and got.history_coverage is not None
    gaps = {g.reason: g.count for g in got.history_coverage.gaps}
    assert gaps.get("below_precision") == (1 if flagged else None)


@pytest.mark.parametrize(
    ("window_s", "days_ago", "imported", "listed"),
    [
        (7 * 86400, 8, True, True),
        (7 * 86400, 6, True, False),
        (0, 400, True, False),
        (7 * 86400, 8, False, False),
    ],
    ids=[
        "older than the window",
        "inside the window",
        "every version kept",
        "no imported document",
    ],
)
async def test_a_time_older_than_the_purge_window_lists_retention_window(
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
    window_s: int,
    days_ago: int,
    imported: bool,
    listed: bool,
) -> None:
    """A version an import replaced after the time asked was live then, and the purge
    deletes it once `knowledge_retired_version_purge_seconds` have passed. Fails when a
    time older than that window is answered with no `retention_window` gap in a
    namespace that holds an imported document, or when the gap is listed for a time
    inside the window, for any time while every version is kept, or in a namespace
    that holds no document of class `imported`."""
    monkeypatch.setattr(past_time.settings, "knowledge_retired_version_purge_seconds", window_s)
    held = AsyncMock(return_value=imported)
    monkeypatch.setattr(past_store, "holds_imported", held)
    asked = past_time._Asked.at(now - timedelta(days=days_ago))
    block = await past_time._coverage(ORG, NS, asked, past_time._Found())
    assert ("retention_window" in [g.reason for g in block.gaps]) is listed
    assert block.complete is not listed
    # The namespace is read only for a time the purge window alone could make incomplete.
    assert held.await_count == (1 if window_s and days_ago > 7 else 0)


@needs_clickhouse
async def test_a_namespace_holds_imported_while_a_row_of_it_has_the_class() -> None:
    """The statement on the real `loom.documents`: a row of class `imported` is found,
    one a later write replaced too until a merge drops it, and another namespace's row
    is not."""
    insert = (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version,"
        " source_class) VALUES "
    )
    ch = LocalCH(
        ddl("documents"),
        insert + f"('{ORG}', '{NS}', 'a.md', 'text', [], 1, 'asserted')",
        insert + f"('{ORG}', 'synced', 'b.md', 'text', [], 1, 'imported')",
        # an import's row a caller's write replaced, not merged yet
        insert + f"('{ORG}', 'both', 'c.md', 'text', [], 1, 'imported')",
        insert + f"('{ORG}', 'both', 'c.md', 'text', [], 2, 'asserted')",
    )
    held = {
        ns: await past_store.holds_imported(ORG, ns, ch=ch)
        for ns in (NS, "synced", "both", "empty")
    }
    assert held == {NS: False, "synced": True, "both": True, "empty": False}


# --------------------------------------------------- a search and another embedding model

_UNSEARCHED = (
    "incomplete: documents live then hold passages under another embedding model, "
    "which the search does not read."
)
_CUT = "incomplete: the answer was cut at its bound."


class _Search:
    """`knowledge.search` at a time a day before `now`, its legs finding nothing, over
    the ingestions `unread` stored under another embedding model, or over the rows of
    `tables`, where the statements run for real. Each document is live now, was live
    then, is unfenced and holds no chunk under today's model unless a case says
    otherwise. `postgres` reads under the Postgres authority, with ClickHouse holding
    what the namespace committed."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        now: datetime,
        tables: LocalCH | None = None,
        *,
        postgres: bool = False,
    ) -> None:
        self.at = now - timedelta(days=1)
        self.k = record_bound_ns(self.at)
        self.unread: list[tuple[str, int]] = []
        self.deleted: set[str] = set()
        # The addresses whose ingestion holds a chunk under today's model too.
        self.read_by_legs: set[str] = set()
        self.asked: list[tuple[list[str], dict[str, Any], int]] = []
        self.judged: list[list[str]] = []
        self.heads_read: list[list[str]] = []
        embedder = SimpleNamespace(model_name=TODAYS, embed=AsyncMock(return_value=[0.0]))

        async def resolve(input: KnowledgeSearchInput) -> SimpleNamespace:
            return SimpleNamespace(input=input)

        monkeypatch.setattr(live, "resolve_search", resolve)
        monkeypatch.setattr(live, "_rerank_endpoint", lambda _input: "")
        monkeypatch.setattr(past_time, "get_embedder", lambda: embedder)
        monkeypatch.setattr(past_time, "_ranked_at", AsyncMock(return_value=[]))
        monkeypatch.setattr(documents_store, "revision_heads", self.revision_heads)
        monkeypatch.setattr(past_time.pg, "enabled", lambda: postgres)

        @asynccontextmanager
        async def published(*_: Any, **__: Any) -> AsyncIterator[None]:
            yield

        monkeypatch.setattr(past_time.pg_validation, "published_reads", published)
        if tables is None:
            monkeypatch.setattr(past_time, "_default_client", lambda: None)
            monkeypatch.setattr(past_store, "other_model_ingestions", self.other_model_ingestions)
            monkeypatch.setattr(past_store, "ingestions_at", self.ingestions_at)
        else:
            for module in (past_time, past_store):
                monkeypatch.setattr(module, "_default_client", lambda: tables)
            # clickhouse-local answers a write time as text, which the fence does not read.
            monkeypatch.setattr(past_time, "_fenced", AsyncMock(return_value=False))

    async def other_model_ingestions(
        self, where: list[str], params: dict[str, Any], *, limit: int, **_: Any
    ) -> list[tuple[str, int]]:
        self.asked.append((where, params, limit))
        return self.unread[:limit]

    async def ingestions_at(
        self, org: str, namespace: str, model: str, uris: list[str], *_: Any
    ) -> list[dict[str, Any]]:
        assert model == TODAYS  # the model the legs read
        self.judged.append(uris)
        row = {"user_id": "-", "ingested_at": self.at}
        return [
            {
                **row,
                "source_uri": u,
                "doc_version": v,
                "newest": v,
                "read_by_legs": int(u in self.read_by_legs),
            }
            for u, v in self.unread
            if u in uris
        ]

    async def revision_heads(
        self, org: str, namespace: str, uris: list[str], **_: Any
    ) -> dict[str, RevisionHead]:
        self.heads_read.append(uris)
        return {u: RevisionHead(2, self.k + 1, 10) for u in uris if u not in self.deleted}

    async def run(self, **filters: Any) -> KnowledgeSearchOutput:
        return await past_time.search_past(
            KnowledgeSearchInput(
                org=ORG, namespace=NS, query="tide tables", known_as_of=self.at, **filters
            )
        )


def _block(out: KnowledgeSearchOutput) -> tuple[list[tuple[str, int | None]], str]:
    """The gaps of a search's block and the part of its sentence that states them."""
    assert out.results == [] and out.coverage is not None
    stated = out.coverage.summary.split(": ", 1)[1].split(" Only this namespace", 1)[0]
    return [(g.reason, g.count) for g in out.coverage.gaps], stated


async def test_a_search_lists_cut_for_a_document_it_could_return_under_another_model(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search at a past time that left out a document live then, whose
    passages are stored under another embedding model, answers a complete block, states
    the gap in the words of a read cut at its bound, or names or counts the document."""
    world = _Search(monkeypatch, now)
    world.unread = [(URI, world.k - 5)]
    out = await world.run(uri_prefix=["notes/"])
    assert _block(out) == ([("cut", None)], _UNSEARCHED)
    assert out.coverage is not None and out.coverage.complete is False
    assert URI not in out.model_dump_json()
    # The statement is asked for the chunks the legs do not read, inside the request's
    # filters, and its one address is judged.
    ((where, params, limit),) = world.asked
    assert "embedding_model != {model:String}" in where
    # Its retirements are those of the models it reads: none in a one-model namespace.
    assert any("embedding_model != {model:String} AND superseded_at <=" in term for term in where)
    assert "(startsWith(source_uri, {pfx0:String}))" in where
    assert (params["model"], params["pfx0"], params["k"]) == (TODAYS, "notes/", world.k)
    assert limit == past_store.UNREAD_BOUND + 1
    assert world.judged == [[URI]]


async def test_a_search_with_nothing_under_another_model_reads_no_more(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search whose namespace holds nothing under another model lists a
    gap, or reads a head or an ingestion for the check."""
    world = _Search(monkeypatch, now)
    out = await world.run()
    assert _block(out) == ([], "complete from 1970-01-01.")
    assert len(world.asked) == 1 and (world.judged, world.heads_read) == ([], [])


async def test_a_search_block_names_no_description(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the block of a search at a past time names the description among
    today's or gives the documents kind another reason than every statement of it: a
    hit carries no description."""
    out = await _Search(monkeypatch, now).run()
    assert out.coverage is not None and "description" not in out.coverage.todays
    assert out.coverage.kinds[0].reason == KIND_LEVELS["documents"][1]


@pytest.mark.parametrize(
    "case", ["deleted since", "withheld", "absent then", "fenced", "read by the legs"]
)
async def test_a_document_the_search_would_not_return_lists_no_gap(
    now: datetime, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when an ingestion under another model lists `cut` although the search left
    no hit of its document out: a document deleted since, a copy of a source nobody
    verified within the bound, a document a restore's record says was deleted at the
    time asked, one an unfinished erasure may cover, and an ingestion with a chunk under
    today's model too, which the legs read."""
    world = _Search(monkeypatch, now)
    uri = withhold(ORG, NS) if case == "withheld" else URI
    world.unread = [(uri, world.k - 5)]
    if case == "deleted since":
        world.deleted = {uri}
    if case == "read by the legs":
        world.read_by_legs = {uri}
    if case == "absent then":
        absent = {"source_uri": uri, "absent": 1, "in_second": 0, "unrecorded": 0, "records": 1}
        monkeypatch.setattr(past_store, "restores_after", AsyncMock(return_value=[absent]))
    if case == "fenced":
        erasure = {"scope_type": "namespace", "scope_value": NS}
        monkeypatch.setattr(
            past_time.ledger_reads, "unfinished_reaching", AsyncMock(return_value=[erasure])
        )
    out = await world.run()
    assert _block(out) == ([], "complete from 1970-01-01.")
    assert out.coverage is not None and out.coverage.complete is True
    if case == "withheld":  # left out before any read of it
        assert (world.heads_read, world.judged) == ([], [])


@pytest.mark.parametrize("why", ["deleted since", "read by the legs"])
async def test_more_unread_ingestions_than_one_read_judges_is_a_read_cut_at_its_bound(
    now: datetime, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Fails when a search that judged a full read of ingestions under another model,
    kept none and left more unjudged answers a complete block, or says a document was
    left out, which it does not know. The ingestions it does not keep are of documents
    deleted since, or hold a chunk under today's model too: those take a place among
    the ones judged."""
    world = _Search(monkeypatch, now)
    world.unread = [(f"gone/{n:04d}.md", world.k - 5) for n in range(past_store.UNREAD_BOUND + 1)]
    dropped = world.deleted if why == "deleted since" else world.read_by_legs
    dropped.update(uri for uri, _version in world.unread)
    assert _block(await world.run()) == ([("cut", None)], _CUT)
    # The one past the bound is not judged, and a kept one decides whatever follows.
    assert sum(len(uris) for uris in world.heads_read) == past_store.UNREAD_BOUND
    dropped.discard(world.unread[0][0])
    assert _block(await world.run()) == ([("cut", None)], _UNSEARCHED)


async def test_a_kept_ingestion_ends_the_judging_at_its_step(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search goes on judging ingestions under another model after one of
    them is kept, or judges more than one step's worth in one read."""
    world = _Search(monkeypatch, now)
    world.unread = [(f"kept/{n:04d}.md", world.k - 5) for n in range(past_store.UNREAD_BOUND)]
    first_step = [uri for uri, _version in world.unread[: past_store.UNREAD_STEP]]
    assert _block(await world.run()) == ([("cut", None)], _UNSEARCHED)
    assert world.heads_read == [first_step]
    assert world.judged == [first_step]
    # A kept one in the second step ends the judging there.
    world.heads_read.clear()
    world.deleted = set(first_step)
    assert _block(await world.run()) == ([("cut", None)], _UNSEARCHED)
    assert [len(uris) for uris in world.heads_read] == [past_store.UNREAD_STEP] * 2


def _chunk(
    uri: str,
    version: int,
    model: str,
    *,
    org: str = ORG,
    namespace: str = NS,
    tags: str = "[]",
    content: str = "text",
) -> str:
    """One embedded chunk of `uri` written at the stamp `version` under `model`."""
    return (
        "INSERT INTO loom.chunks (org, namespace, embedding_model, source_uri, chunk_idx, "
        f"doc_version, content, tags, embedding_dim, embedding) VALUES ('{org}', "
        f"'{namespace}', '{model}', '{uri}', 0, {version}, '{content}', {tags}, 3072, "
        "arrayWithConstant(3072, toBFloat16(0.1)))"
    )


def _retired(uri: str, version: int, model: str, at: datetime) -> str:
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) VALUES ('{ORG}', '{NS}', '{model}', '{uri}', {version}, "
        f"toDateTime('{at:%Y-%m-%d %H:%M:%S}', 'UTC'))"
    )


@needs_clickhouse
@pytest.mark.parametrize(
    ("filters", "left_out"),
    [
        ({}, True),
        ({"uri_prefix": ["other/"]}, True),
        ({"uri_prefix": ["docs/"]}, False),
        ({"tags": ["harbour"]}, False),
        ({"tags": ["ledger"]}, True),
    ],
    ids=["no filter", "its prefix", "another prefix", "a tag it lacks", "its tag"],
)
async def test_a_filter_that_excludes_the_document_under_another_model_lists_no_gap(
    now: datetime, monkeypatch: pytest.MonkeyPatch, filters: dict[str, Any], left_out: bool
) -> None:
    """The statements on the real tables. Under `other/`, one document has its passages
    of the time asked under the earlier model, and one has an ingestion live then under
    each model, which counts as both are served. Under `docs/` are documents under
    today's model, and under the earlier one a document of another org, one of another
    namespace, one retired by the time asked and one written after it. Fails when a
    search whose filters exclude the documents in `other/` lists `cut`, when one whose
    filters admit them does not, or when any document under `docs/` counts."""
    at = now - timedelta(days=1)
    written = record_bound_ns(at) - 5
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk("other/ledger.md", written, EARLIER, tags="['ledger']"),
        _chunk("other/both.md", written - 1, EARLIER, tags="['ledger']"),
        _chunk("other/both.md", written, TODAYS, tags="['ledger']"),
        _chunk("docs/tides.md", written, TODAYS, tags="['harbour']"),
        _chunk("docs/pilots.md", written, TODAYS, tags="['harbour', 'ledger']"),
        _chunk("docs/elsewhere.md", written, EARLIER, org="globex", tags="['ledger']"),
        _chunk("docs/other-space.md", written, EARLIER, namespace="other", tags="['ledger']"),
        _chunk("docs/retired.md", written, EARLIER, tags="['ledger']"),
        _retired("docs/retired.md", written, EARLIER, at - timedelta(hours=1)),
        _chunk("docs/later.md", written + 10, EARLIER, tags="['ledger']"),
    )
    world = _Search(monkeypatch, now, tables)
    assert _block(await world.run(**filters)) == (
        ([("cut", None)], _UNSEARCHED) if left_out else ([], "complete from 1970-01-01.")
    )
    # Only the two documents are ever judged, and only when the filters admit them.
    assert world.heads_read == ([["other/both.md", "other/ledger.md"]] if left_out else [])


_MOVED = "other/moved.md"
_COMPLETE: tuple[list[tuple[str, int | None]], str] = ([], "complete from 1970-01-01.")
_LEFT_OUT: tuple[list[tuple[str, int | None]], str] = ([("cut", None)], _UNSEARCHED)


@needs_clickhouse
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize(
    ("beside", "clickhouse", "postgres"),
    [
        ([], _COMPLETE, _COMPLETE),
        ([("other/ledger.md", 0, EARLIER, "live")], _LEFT_OUT, _LEFT_OUT),
        ([(_MOVED, 0, TODAYS, "retired")], _LEFT_OUT, _LEFT_OUT),
        ([(_MOVED, -1, EARLIER, "live")], _LEFT_OUT, _COMPLETE),
        ([(_MOVED, 1, EARLIER, "live")], _LEFT_OUT, _LEFT_OUT),
        ([(_MOVED, -1, TODAYS, "live")], _COMPLETE, _COMPLETE),
    ],
    ids=[
        "alone",
        "beside a document the legs do not read",
        "its chunk under today's model retired by then",
        "the newest, beside an older one under the earlier model alone",
        "beside a newer one under the earlier model alone",
        "the newest, beside an older one under today's model",
    ],
)
async def test_an_ingestion_the_legs_read_too_is_not_one_the_search_left_out(
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    beside: list[tuple[str, int, str, str]],
    clickhouse: tuple[list[tuple[str, int | None]], str],
    postgres: tuple[list[tuple[str, int | None]], str],
) -> None:
    """The statements on the real tables. One ingestion holds chunks under today's model
    and under the earlier one, as a move writes them; each case sets one more row beside
    it: a chunk at a stamp before or after it, or the retirement of its chunk under
    today's model an hour before the time asked. Fails when a search lists `cut` for
    the ingestion while its legs read it, or lists none for one they do not read: one
    whose chunk under today's model was retired by then, and one under the earlier
    model alone, which under the Postgres authority counts only when it is the
    document's newest. Fails too when the document read at that time, under the
    Postgres authority, serves another ingestion than the newest."""
    at = now - timedelta(days=1)
    k = record_bound_ns(at)
    written = k - 5
    rows = [
        _retired(uri, written, model, at - timedelta(hours=1))
        if state == "retired"
        else _chunk(uri, written + offset, model)
        for uri, offset, model, state in beside
    ]
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk(_MOVED, written, EARLIER),
        _chunk(_MOVED, written, TODAYS),
        *rows,
    )
    world = _Search(monkeypatch, now, tables, postgres=authority == "postgres")
    assert _block(await world.run()) == (postgres if authority == "postgres" else clickhouse)
    if beside != [(_MOVED, -1, TODAYS, "live")]:
        return
    # The document read at that time: the newer ingestion alone under the Postgres
    # authority, both under the ClickHouse authority.
    head = DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=_MOVED,
        doc_id="doc-2",
        content="text",
        version=k + 10,
        ingested_at=now,
        revision=3,
    )
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=head))
    got = await past_time._get_at(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=_MOVED, known_as_of=at),
        past_time._Asked.at(at),
    )
    assert got.passages is not None
    assert [p.doc_version for p in got.passages] == (
        [written] if authority == "postgres" else [written - 1, written]
    )


# ------------------------------------------- a document read and another embedding model


@needs_clickhouse
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize(
    ("ingestions", "both", "newest"),
    [
        ([(10, TODAYS, "old"), (5, EARLIER, "new")], ["old", "new"], ["new"]),
        ([(10, EARLIER, "old"), (5, TODAYS, "new")], ["old", "new"], ["new"]),
        ([(10, TODAYS, "old"), (5, TODAYS, "new")], ["old", "new"], ["new"]),
        ([(5, EARLIER, "new")], ["new"], ["new"]),
        ([(5, TODAYS, "new"), (5, EARLIER, "copy")], ["new"], ["new"]),
        # With no chunk under today's model, the model whose name sorts last is read.
        ([(5, "model-third", "new"), (5, EARLIER, "copy")], ["new"], ["new"]),
    ],
    ids=[
        "the newer under another model",
        "the older under another model",
        "both under today's model",
        "one ingestion under another model",
        "one ingestion under both models",
        "one ingestion under two other models",
    ],
)
async def test_a_document_read_serves_each_ingestion_live_then_whatever_its_model(
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    ingestions: list[tuple[int, str, str]],
    both: list[str],
    newest: list[str],
) -> None:
    """The statement on the real tables, for a document written again since the time
    asked. Each ingestion is written `ago` stamps before that time and is live then.
    Beside them sit an ingestion retired by then, one written after it, and one an
    erasure stamped, which is under another model and newer than those served. Fails
    when `knowledge.get` at that time returns anything of the stamped ingestion, leaves
    out an ingestion live then because its passages are stored under another embedding
    model than today's, serves an ingestion twice that has chunks under two models, or,
    under the Postgres authority, serves an older ingestion than the newest live then."""
    at = now - timedelta(days=1)
    k = record_bound_ns(at)
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        *[_chunk(URI, k - ago, model, content=text) for ago, model, text in ingestions],
        # Retired after the time asked, so live then.
        *[_retired(URI, k - ago, model, at + timedelta(hours=1)) for ago, model, _ in ingestions],
        _chunk(URI, k - 20, TODAYS, content="retired by then"),
        _retired(URI, k - 20, TODAYS, at - timedelta(hours=1)),
        _chunk(URI, k + 10, TODAYS, content="written after"),
        _chunk("notes/other.md", k - 1, EARLIER, content="another document"),
        # Newer than every ingestion served, and stamped as an erasure stamps a chunk.
        _chunk(URI, k - 1, EARLIER, content="erased"),
        "ALTER TABLE loom.chunks UPDATE doc_superseded_at = now() "
        f"WHERE doc_version = {k - 1} AND source_uri = '{URI}' "
        "SETTINGS mutations_sync = 2",
    )
    monkeypatch.setattr(past_store, "_default_client", lambda: tables)
    monkeypatch.setattr(past_time.pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(past_time, "get_embedder", lambda: SimpleNamespace(model_name=TODAYS))
    # clickhouse-local answers a write time as text, which the fence does not read.
    monkeypatch.setattr(past_time, "_fenced", AsyncMock(return_value=False))
    head = _head(now, k + 10, revision=3)
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=head))
    got = await past_time._get_at(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, known_as_of=at),
        past_time._Asked.at(at),
    )
    assert (got.found, got.as_recorded) == (True, "identified") and got.passages is not None
    served = newest if authority == "postgres" else both
    assert [p.content for p in got.passages] == served
    assert got.doc_version == k - min(ago for ago, _model, _text in ingestions)
    assert got.history_coverage is not None and got.history_coverage.gaps == [
        g for g in got.history_coverage.gaps if g.reason == "todays"
    ]


@needs_clickhouse
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_search_and_a_document_read_agree_on_the_ingestions_live_then(
    now: datetime, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The statements on the real tables, for a document with two ingestions live at the
    time asked: the older under today's embedding model, which the search legs rank a
    hit of, and the newer under another. Fails when the search serves a hit of an
    ingestion the document read at the same time does not serve. Under the Postgres
    authority the newest ingestion stands for the document whatever its model: the hit
    of the older one leaves and the newer one is what the search left out. Under the
    ClickHouse authority both are served, so the hit stays beside the same gap."""
    from server.knowledge.app import hit_documents

    at = now - timedelta(days=1)
    k = record_bound_ns(at)
    old, new = k - 10, k - 5
    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk(URI, old, TODAYS, content="old"),
        _chunk(URI, new, EARLIER, content="new"),
        *[_retired(URI, v, m, at + timedelta(hours=1)) for v, m in ((old, TODAYS), (new, EARLIER))],
    )
    postgres = authority == "postgres"
    world = _Search(monkeypatch, now, tables, postgres=postgres)
    monkeypatch.setattr(hit_documents, "fill", AsyncMock())
    monkeypatch.setattr(
        documents_store, "get_one", AsyncMock(return_value=_head(now, k + 10, revision=3))
    )
    got = await past_time._get_at(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, known_as_of=at),
        past_time._Asked.at(at),
    )
    assert got.passages is not None
    read = sorted({p.doc_version for p in got.passages})
    assert read == ([new] if postgres else [old, new])

    hit = ChunkHit(NS, URI, 0, "old", [], 0.1, doc_version=old)
    monkeypatch.setattr(past_time, "_ranked_at", AsyncMock(return_value=[hit]))
    out = await world.run()
    assert out.coverage is not None
    assert [h.doc_version for h in out.results] == ([] if postgres else [old])
    assert ("cut", None) in [(g.reason, g.count) for g in out.coverage.gaps]
    assert _UNSEARCHED.removeprefix("incomplete: ").removesuffix(".") in out.coverage.summary


# ------------------------------------------- a search and what ranked its lexical leg


async def test_a_search_at_a_past_time_names_what_ranked_its_lexical_leg(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lexical leg runs as it is over stand-in statements, in a namespace whose
    postings are complete. Its ranking returns a full window of chunks of one score for
    a page of two, so the group statement fills the page. Fails when the answer for a
    past record time leaves out what ranked the leg, which is the chunks' text, or the
    leg whose tie group the short list ordered."""
    legs = past_time._ranked_at  # `_Search` stands in for it
    world = _Search(monkeypatch, now)
    monkeypatch.setattr(past_time, "_ranked_at", legs)
    tied = [
        {
            "namespace": NS,
            "source_uri": f"notes/{at}.md",
            "chunk_idx": 0,
            "doc_version": world.k - 5,
            "content": "tide tables",
            "context": "",
            "tags": [],
            "distance": at / 10,
            "lexical": 2.0,
            "lexical_bits": 2000,
        }
        for at in range(4)
    ]

    async def stats(_ch: Any, **asked: Any) -> tuple[float, list[float]]:
        return 10.0, [1.0] * len(asked["tokens"])

    bm25 = lexical_leg.knowledge_bm25
    monkeypatch.setattr(bm25, "lexical_stats", stats)
    monkeypatch.setattr(bm25, "postings_namespaces", AsyncMock(return_value=frozenset({NS})))
    monkeypatch.setattr(lexical_leg.lexical, "ranked", AsyncMock(return_value=tied))
    monkeypatch.setattr(lexical_leg.lexical, "tie_group", AsyncMock(return_value=tied[:2]))
    monkeypatch.setattr(
        lexical_leg.source_candidates, "chunks_at", AsyncMock(return_value=tied[:2])
    )
    out = await world.run(search_mode="lexical", top_k=2, collapse_sections=False)
    assert (out.lexical_methods, out.tie_shortlisted_legs) == (["text"], ["lexical"])
