"""A read of one document answers a copy of an assigned source nobody verified within
the bound as it answers an address that holds nothing, and never asks the store for it.

Each case gives the reader a store that fails the test when it is asked for the withheld
address, so a reader that asks the store before `copy_freshness.hidden` fails here.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.datetimes import utc_now
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeOutlineInput,
    KnowledgeReadsInput,
    KnowledgeSearchInput,
    _SearchHit,
)
from server.knowledge.app import (
    document_reads,
    document_rules,
    drafts,
    hit_documents,
    past_time,
    reads,
    report_refs,
    source_corpus,
    source_documents,
)
from server.knowledge.app.search import ChunkHit
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.drafts import DraftRow
from server.knowledge.store import chunks as chunks_store
from server.knowledge.store import document_drafts as drafts_store
from server.knowledge.store import documents as documents_store
from server.knowledge.store import past_time as past_store
from server.knowledge.store import source_access as source_access_store
from server.knowledge.store.documents import DocumentHead, DocumentRow, RevisionHead
from tests.unit.withheld_copies import SOURCE_ID, withhold

ORG, NS = "acme", "team"
THERE = "notes/there.md"  # an address the fake store holds a document at
ABSENT = "notes/absent.md"  # an address that holds nothing
# A copy of another source of the namespace, which holds no stamp past the bound.
VERIFIED = assigned_uri("7b1e2c3d-4f5a-4b6c-8d7e-9f0a1b2c3d4e", "doc-2")
DRAFT_ID = "00000000-0000-4000-8000-000000000001"
PROPOSED = "# Proposed\n\nAn agent's edit held for review.\n"


class Store:
    """The document store as these readers ask it. It holds one document, at `THERE`,
    and fails the test when a read names the withheld address. `rows` are the whole
    rows `get_one` answers, by address."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, withheld: str) -> None:
        self.withheld = withheld
        self.asked: list[str] = []
        self.rows: dict[str, DocumentRow] = {}
        monkeypatch.setattr(source_access_store, "active_sources", AsyncMock(return_value=[]))
        for name in ("get_one", "known_uris", "document_heads", "ordinary_live_source_uris"):
            monkeypatch.setattr(documents_store, name, getattr(self, name))
        monkeypatch.setattr(documents_store, "revision_heads", self.revision_heads)
        monkeypatch.setattr(documents_store, "page_documents", self.page_documents)
        monkeypatch.setattr(chunks_store, "list_for_doc", self.list_for_doc)

    def _held(self, read: str, uris: list[str]) -> list[str]:
        assert self.withheld not in uris, f"{read} was asked for a withheld copy"
        self.asked.extend(uris)
        return [uri for uri in uris if uri == THERE]

    async def get_one(self, org: str, namespace: str, uri: str, **_: Any) -> DocumentRow | None:
        self._held("get_one", [uri])
        return self.rows.get(uri)

    async def list_for_doc(self, org: str, namespace: str, uri: str, **_: Any) -> list[Any]:
        self._held("list_for_doc", [uri])
        return []

    async def known_uris(self, org: str, namespace: str, uris: list[str], **_: Any) -> set[str]:
        return set(self._held("known_uris", uris))

    async def ordinary_live_source_uris(
        self, org: str, namespace: str, uris: list[str], **_: Any
    ) -> set[str]:
        return set(self._held("ordinary_live_source_uris", uris))

    async def document_heads(
        self, org: str, namespace: str, uris: list[str], **_: Any
    ) -> dict[str, DocumentHead]:
        return {uri: DocumentHead(7, "sha", "-", 1) for uri in self._held("document_heads", uris)}

    async def revision_heads(
        self, org: str, namespace: str, uris: list[str], **_: Any
    ) -> dict[str, RevisionHead]:
        return {uri: RevisionHead(3, 30, 10) for uri in self._held("revision_heads", uris)}

    async def page_documents(
        self, org: str, addresses: list[tuple[str, str]], **_: Any
    ) -> list[dict[str, Any]]:
        self._held("page_documents", [uri for _namespace, uri in addresses])
        return []


@pytest.fixture
def uri() -> str:
    return withhold(ORG, NS)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, uri: str) -> Store:
    return Store(monkeypatch, uri)


def _as_absent(output: Any, uri: str) -> dict[str, Any]:
    """An answer about `uri`, with its address replaced by the absent one's."""
    return output.model_dump() | {"source_uri": ABSENT}


async def test_a_withheld_copy_answers_as_a_missing_document(store: Store, uri: str) -> None:
    """Fails when `knowledge.get`, the mining read or a report's read of one document
    reads a withheld copy, or answers it with a field an absent address does not have."""

    def get(source_uri: str) -> KnowledgeGetInput:
        return KnowledgeGetInput(org=ORG, namespace=NS, source_uri=source_uri)

    absent = await document_reads.handle_knowledge_get(get(ABSENT))
    assert not absent.found
    served = await document_reads.handle_knowledge_get(get(uri))
    assert _as_absent(served, uri) == absent.model_dump()
    mined = await document_reads.ordinary_get(get(uri))
    # the mining read serves no drafts; to a writer, knowledge.get answers an empty list
    assert _as_absent(mined, uri) == absent.model_dump() | {"drafts": None}
    assert await document_reads.document_copy(ORG, NS, uri, publish=False) is None
    assert await document_reads.document_copy(ORG, NS, uri, "", publish=False) is None
    assert store.asked == [ABSENT]


class Drafts:
    """The drafts store as knowledge.get and knowledge.list ask it: every address holds
    one open draft of the caller with its text, `PROPOSED`. It fails the test when a
    read names the withheld address."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, withheld: str) -> None:
        self.withheld = withheld
        self.excluded: list[dict[str, Any]] = []
        for name in ("get", "of_document", "full_rows", "of_namespaces", "of_actor"):
            monkeypatch.setattr(drafts_store, name, getattr(self, name))

    def _row(self, uri: str) -> DraftRow:
        assert uri != self.withheld, "the drafts store was asked for a withheld copy"
        at = utc_now().replace(tzinfo=None)
        return DraftRow(
            org=ORG,
            namespace=NS,
            source_uri=uri,
            draft_id=DRAFT_ID,
            agent="ci-bot",
            user_id="-",
            session_id="s1",
            actor=document_rules.review_actor(),
            token_creator="",
            title="Proposed",
            description="",
            content=PROPOSED,
            tags=(),
            metadata="{}",
            source_class="direct",
            content_sha256="a" * 64,
            change_note="",
            base_revision=0,
            replaces=(),
            derived_from="",
            state="open",
            state_note="",
            decided_by="",
            decided_channel="",
            decided_at=None,
            published_revision=0,
            clears=(),
            keeps_open=(),
            anchor_commits=(),
            created_at=at,
            updated_at=at,
            version=1,
            bytes=len(PROPOSED),
        )

    async def get(self, org: str, namespace: str, uri: str, draft_id: str, **_: Any) -> DraftRow:
        return self._row(uri)

    async def of_document(self, org: str, namespace: str, uri: str, **_: Any) -> list[DraftRow]:
        return [replace(self._row(uri), content="")]

    async def full_rows(
        self, org: str, keys: list[tuple[str, str, str]], **_: Any
    ) -> list[DraftRow]:
        return [self._row(uri) for _namespace, uri, _id in keys]

    async def of_namespaces(self, org: str, namespaces: list[str], **kw: Any) -> list[DraftRow]:
        return self._listed(kw["exclude"])

    async def of_actor(self, org: str, namespaces: list[str], **kw: Any) -> list[DraftRow]:
        return self._listed(kw["exclude"])

    def _listed(self, exclude: Any) -> list[DraftRow]:
        params: dict[str, Any] = {}
        assert exclude(params), "the drafts were listed with no withheld address left out"
        self.excluded.append(params)
        return []


@pytest.mark.document_drafts
async def test_a_withheld_copy_serves_none_of_its_drafts(
    store: Store, uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `knowledge.get` serves a draft of a withheld copy, asked by `draft_id`
    or as the caller's own (`draft: "mine"`), or asks the drafts store for it, and when
    knowledge.list's drafts leave its address in. The address that holds nothing, asked
    by `draft_id`, is the control: its draft is served with its text."""
    Drafts(monkeypatch, uri)
    control = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=ABSENT, draft_id=DRAFT_ID)
    )
    assert control.draft is not None and control.draft.content == PROPOSED
    for asked in ({"draft_id": DRAFT_ID}, {"draft": "mine"}):
        served = await document_reads.handle_knowledge_get(
            KnowledgeGetInput(org=ORG, namespace=NS, source_uri=uri, **asked)
        )
        assert (served.found, served.your_draft, served.draft, served.drafts) == (
            False,
            None,
            None,
            [],
        )
    listing = Drafts(monkeypatch, uri)
    await drafts.listed(ORG, actor="", mine=[NS], writer_namespaces=[NS])
    assert [p["wh_pairs"] for p in listing.excluded] == [[(NS, SOURCE_ID)]] * 2


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """The time a read at a past time takes as now, held still, with the reads it makes
    beside the document store answered as for a namespace that stores nothing else."""
    held = utc_now()
    monkeypatch.setattr(past_time, "utc_now", lambda: held)
    monkeypatch.setattr(past_time, "namespace_retention_days", AsyncMock(return_value=0))
    monkeypatch.setattr(past_time.ledger_reads, "unfinished_reaching", AsyncMock(return_value=[]))
    monkeypatch.setattr(past_store, "retained_from", AsyncMock(return_value=0))
    monkeypatch.setattr(past_store, "holds_imported", AsyncMock(return_value=False))
    monkeypatch.setattr(past_store, "restores_after", AsyncMock(return_value=[]))
    return held


async def test_a_withheld_copy_is_missing_at_a_past_time_and_by_revision(
    store: Store, uri: str, now: datetime
) -> None:
    """Fails when `knowledge.get` with `known_as_of` or `revision` reads a withheld
    copy, or answers it with a field an absent address does not have. A copy of a
    source verified within the bound is the control: it is read and served."""
    store.rows[VERIFIED] = DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=VERIFIED,
        doc_id="doc-2",
        content="text",
        version=1,
        ingested_at=now,
        revision=3,
    )
    for when in ({"known_as_of": now}, {"revision": 3}):

        def get(source_uri: str, when: dict[str, Any] = when) -> KnowledgeGetInput:
            return KnowledgeGetInput(org=ORG, namespace=NS, source_uri=source_uri, **when)

        absent = await document_reads.handle_knowledge_get(get(ABSENT))
        assert not absent.found and absent.history_coverage is not None
        control = await document_reads.handle_knowledge_get(get(VERIFIED))
        assert (control.found, control.content, control.as_recorded) == (True, "text", "exact")
        served = await document_reads.handle_knowledge_get(get(uri))
        assert _as_absent(served, uri) == absent.model_dump()
    assert store.asked == [ABSENT, VERIFIED] * 2


async def test_a_search_at_a_past_time_drops_a_hit_whose_source_passed_the_bound(
    store: Store, uri: str, now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search with `known_as_of` keeps a hit of a copy whose source passed
    the bound after the legs ranked it, or reads its head or its ingestions. The hit of
    the document beside it is the control: it is kept."""
    listed: list[list[str]] = []

    async def ingestions_at(
        org: str, namespace: str, model: str, uris: list[str], *_: Any
    ) -> list[dict[str, Any]]:
        listed.append(uris)
        return [
            {"source_uri": u, "doc_version": 10, "user_id": "-", "ingested_at": now, "newest": 10}
            for u in uris
        ]

    monkeypatch.setattr(past_store, "ingestions_at", ingestions_at)

    def hit(source_uri: str) -> ChunkHit:
        return ChunkHit(
            namespace=NS,
            source_uri=source_uri,
            chunk_idx=0,
            content="text",
            tags=[],
            distance=0.1,
            doc_version=10,
        )

    kept, heads = await past_time._kept(
        KnowledgeSearchInput(org=ORG, namespace=NS, query="text", known_as_of=now),
        past_time._Asked.at(now),
        "fixture",
        [hit(uri), hit(THERE)],
        past_time._Restores([]),
    )
    assert [h.source_uri for h in kept] == [THERE] and list(heads) == [THERE]
    assert store.asked == [THERE] and listed == [[THERE]]


async def test_the_outline_and_its_section_read_answer_as_for_a_missing_document(
    store: Store, uri: str
) -> None:
    """Fails when the outline, or its read of one section, reads the withheld copy's
    row or its chunks."""

    def outline(source_uri: str, **kw: Any) -> KnowledgeOutlineInput:
        return KnowledgeOutlineInput(org=ORG, namespace=NS, source_uri=source_uri, **kw)

    absent = await document_reads.handle_knowledge_outline(outline(ABSENT))
    assert not absent.found
    for kw in ({}, {"section_path": ["Intro"], "include_children": True}):
        out = await document_reads.handle_knowledge_outline(outline(uri, **kw))
        assert _as_absent(out, uri) == absent.model_dump()
    assert store.asked == [ABSENT]


async def test_the_chunk_head_and_address_reads_leave_a_withheld_copy_out(
    store: Store, uri: str
) -> None:
    """Fails when the chunks handed to synthesis, the heads a review reads, the
    addresses a report may name or the documents guidance cites include a withheld
    copy: each answers it as an address that holds nothing and still answers the
    document beside it."""
    assert await document_reads.document_chunks(ORG, NS, uri) == []
    assert await document_reads.document_heads(ORG, NS, [uri, THERE]) == {
        THERE: DocumentHead(7, "sha", "-", 1)
    }
    known = await document_reads.known_documents(ORG, NS, [(uri, ""), (THERE, "")], publish=False)
    assert known == {(THERE, "")}
    assert await document_reads.ordinary_source_uris(ORG, NS, {uri, THERE}) == {THERE}
    assert store.asked == [THERE, THERE, THERE]


async def test_synthesis_over_named_documents_sends_a_withheld_copy_to_the_mirrored_leg(
    store: Store, uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the corpus of a synthesis reads a withheld copy as the namespace's
    own document: it is looked for among the mirrored copies, as a missing one is."""
    mirrored = AsyncMock(return_value=None)
    monkeypatch.setattr(source_documents, "get", mirrored)
    plan = SimpleNamespace(org=ORG, failed=False, unread=False)
    corpus = await source_corpus.load(
        plan, NS, [uri], ordinary_chunks=document_reads.served_chunks, model="fixture"
    )
    assert (corpus.chunks, corpus.documents, store.asked) == ([], 0, [])
    mirrored.assert_awaited_once_with(plan, NS, uri)


async def test_the_reads_report_counts_a_withheld_address_as_one_that_holds_nothing(
    store: Store, uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `knowledge.reads` drops the calls at a withheld address: it counts
    the `knowledge.get` calls of the event log at any address, so it reports them at an
    address that holds nothing, and a dropped row would tell the two apart."""

    async def agent_opens(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        row = {"reads": 4, "agents": 2, "last_read_at": "2026-01-02 00:00:00"}
        return [{"source_uri": uri, **row}, {"source_uri": ABSENT, **row}]

    monkeypatch.setattr(documents_store, "agent_opens", agent_opens)
    out = await reads.handle_knowledge_reads(KnowledgeReadsInput(org=ORG, namespace=NS))
    assert [r["source_uri"] for r in out.reads] == [uri, ABSENT]


async def test_a_hit_whose_source_passed_the_bound_leaves_the_page(store: Store, uri: str) -> None:
    """Fails when the page keeps a hit of a copy whose source passed the bound after
    the legs ranked it, or reads its document row."""

    def hit(source_uri: str) -> _SearchHit:
        return _SearchHit(
            source_uri=source_uri,
            chunk_idx=0,
            content="text",
            tags=[],
            distance=0.1,
            similarity=0.9,
            namespace=NS,
        )

    hits = [hit(uri), hit(THERE)]
    await hit_documents.fill(ORG, hits)
    assert [h.source_uri for h in hits] == [THERE] and store.asked == [THERE]


async def test_a_withheld_copy_gets_no_source_state_read(store: Store, uri: str) -> None:
    """Fails when the source state read a pack's or a stack's passages make asks the
    store for the document of a copy whose source passed the bound, or answers a value
    for it: the copy's source reads unknown, and the other copy's document is read."""

    def chunk(source_uri: str) -> ChunkHit:
        return ChunkHit(NS, source_uri, 0, "text", [], 0.1, source_class="imported")

    states = await hit_documents.source_states(ORG, [chunk(uri), chunk(VERIFIED)])
    assert states == {(NS, uri): "", (NS, VERIFIED): ""}
    assert store.asked == [VERIFIED]


async def test_a_reference_to_a_withheld_copy_finds_nothing(store: Store, uri: str) -> None:
    """Fails when a correction's reader learns the revision of a withheld copy."""
    now = await report_refs.revisions_now(
        {"org": ORG, "namespace": NS},
        [f"document:{uri}", f"document:{THERE}"],
        admin=False,
        person=None,
    )
    assert now == {f"document:{uri}": None, f"document:{THERE}": 3}
    assert store.asked == [THERE]
