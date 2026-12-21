"""`expected_revision` on knowledge writes: a guarded write stores only over the live
revision it names, answers `conflict` with the live document otherwise and `unchanged`
when the document already holds what it sends, decides on a sequentially consistent read
before it embeds and again under its source's claim, and under the Postgres authority
answers a head an unclaimed writer moved as a `conflict`, a delete's with no governance
record."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.core import pg
from server.core.ch import sequential_reads_active
from server.core.errors import ValidationError
from server.core.store import governance_outbox
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeBulkDeleteInput,
    KnowledgeDeleteInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import datasets
from server.knowledge.app import writes as kh
from server.knowledge.domain import mark_notes
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.test_knowledge_delete_looks_again import URI, _upsert
from tests.unit.test_knowledge_write_claims import _Claimed


def _guarded(content: str, expected: int, *, uri: str = URI, **more: Any) -> Any:
    body = KnowledgeUpsertInput(
        org="o",
        namespace="n",
        source_uri=uri,
        content=content,
        title="T",
        expected_revision=expected,
        **more,
    )
    return asyncio.run(kh.handle_knowledge_upsert(body))


def _bulk(entries: list[dict[str, Any]]) -> Any:
    body = KnowledgeBulkAddInput(org="o", namespace="n", entries=entries)
    return asyncio.run(kh.handle_knowledge_bulk_add(body))


def _entry(uri: str, content: str, expected: int | None = None) -> dict[str, Any]:
    return {"source_uri": uri, "content": content, "title": "T", "expected_revision": expected}


def _moves_the_head(store: _Claimed, uri: str = URI, content: str = "theirs") -> None:
    """Another write of `uri` lands: its version past the head, revision 2, `content`."""
    held = store.documents[uri]
    moved = {"version": held.version + 100, "revision": 2, "content": content}
    store.documents[uri] = held.model_copy(update=moved)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Claimed:
    """A document at revision 1, written before the test's write."""
    store = _Claimed(monkeypatch)
    asyncio.run(_upsert("first text"))
    return store


def _stored(store: _Claimed) -> tuple[int, int, int]:
    """What the store took so far: document rows, chunk rows and embedded texts."""
    return store.document_inserts, len(store.chunks), len(store.embedder.texts)


def test_early_conflict_spends_no_embedding(store: _Claimed) -> None:
    """Fails when a stale guard embeds, takes the claim or writes anything before it is
    answered: the read before the embedding already shows the conflict."""
    before, takes = _stored(store), len(store.claims.takes)
    out = _guarded("second text", 5)
    assert (out.outcome, out.revision, out.written, out.conflict) == ("conflict", 1, False, True)
    assert out.current is not None and out.current.revision == 1
    assert out.current.content_sha256 == store.documents[URI].content_sha256
    assert out.current.written_at == store.documents[URI].ingested_at
    assert out.doc_id == store.documents[URI].doc_id and out.chunks_created == 0
    assert out.note == mark_notes.conflict_note(URI, out.current, expected=5)
    assert _stored(store) == before and len(store.claims.takes) == takes
    assert store.documents[URI].content == "first text"


def test_create_only_on_a_live_document(store: _Claimed) -> None:
    out = _guarded("second text", 0)
    assert (out.outcome, out.revision) == ("conflict", 1)
    assert out.note == f"Not written: a document already exists at {URI} (revision 1)."


@pytest.mark.parametrize("op", ["add", "upsert", "bulk_add"])
@pytest.mark.parametrize("guarded", [True, False])
def test_advisory_read_is_sequential_only_when_guarded(
    monkeypatch: pytest.MonkeyPatch, store: _Claimed, op: str, guarded: bool
) -> None:
    """Fails when a guarded write answers from a read a lagging replica served (a false
    `conflict`), or an unguarded one pays for a sequentially consistent read."""
    read = "get_many_by_uris" if op == "bulk_add" else "get_one"
    seen: list[bool] = []
    reader = getattr(documents_repo, read)

    async def recorded(*a: Any, **kw: Any) -> Any:
        seen.append(sequential_reads_active())
        return await reader(*a, **kw)

    monkeypatch.setattr(documents_repo, read, recorded)
    expected = 1 if guarded else None
    if op == "bulk_add":
        _bulk([_entry(URI, "second text", expected)])
    else:
        cls = KnowledgeAddInput if op == "add" else KnowledgeUpsertInput
        body = cls(
            org="o",
            namespace="n",
            source_uri=URI,
            content="second text",
            expected_revision=expected,
        )
        handler = kh.handle_knowledge_add if op == "add" else kh.handle_knowledge_upsert
        asyncio.run(handler(body))  # type: ignore[arg-type]
    assert seen[0] is guarded


def test_conflict_found_under_the_claim_stores_nothing(store: _Claimed) -> None:
    """Fails when a guarded write whose source another write took while it embedded is
    stored: it would replace a revision it never read."""
    embed_many = store.embedder.embed_many

    async def another_write_lands(texts: list[str]) -> list[list[float]]:
        _moves_the_head(store)
        return await embed_many(texts)

    store.embedder.embed_many = another_write_lands  # type: ignore[method-assign]
    inserts, chunks = store.document_inserts, len(store.chunks)
    out = _guarded("second text", 1)
    assert (out.outcome, out.revision, out.written) == ("conflict", 2, False)
    assert out.current is not None and out.current.revision == 2
    assert out.note == mark_notes.conflict_note(URI, out.current, expected=1)
    assert store.at_embed  # it embedded before the claim, as an unguarded write does
    assert (store.document_inserts, len(store.chunks)) == (inserts, chunks)
    assert store.documents[URI].content == "theirs"


@pytest.mark.parametrize("op", ["upsert", "bulk_add"])
def test_unchanged_found_under_the_claim_stores_nothing(store: _Claimed, op: str) -> None:
    """Fails when a guarded write whose source another write moved, while it embedded, to
    a row holding this write's own fields answers `conflict` or stores again: the
    document holds what it sends, so it is `unchanged` at the moved revision."""
    embed_many = store.embedder.embed_many

    async def the_same_text_lands(texts: list[str]) -> list[list[float]]:
        if store.documents[URI].revision == 1:
            _moves_the_head(store, content="second text")
        return await embed_many(texts)

    store.embedder.embed_many = the_same_text_lands  # type: ignore[method-assign]
    inserts, chunks = store.document_inserts, len(store.chunks)
    if op == "bulk_add":
        [out] = _bulk([_entry(URI, "second text", 1)]).outcomes
    else:
        out = _guarded("second text", 1)
    assert (out.outcome, out.revision, out.written, out.conflict) == (
        "unchanged",
        2,
        False,
        False,
    )
    assert out.current is None and store.at_embed
    assert (store.document_inserts, len(store.chunks)) == (inserts, chunks)


def test_retry_of_a_stored_write_answers_unchanged(store: _Claimed) -> None:
    """Fails when the repeat of a guarded write whose answer was lost answers `conflict`
    or stores the text again: the client could not tell its write landed."""
    first = _guarded("second text", 1)
    assert (first.outcome, first.revision, first.written) == ("published", 2, True)
    before = _stored(store)
    again = _guarded("second text", 1)
    assert (again.outcome, again.revision, again.written, again.conflict) == (
        "unchanged",
        2,
        False,
        False,
    )
    assert again.current is None and again.note == ""
    assert again.doc_id == store.documents[URI].doc_id
    assert _stored(store) == before


def test_an_unguarded_resend_is_stored_again(store: _Claimed) -> None:
    """A reindex, a rechunk or a new embedding sends the text the document holds on
    purpose: without a guard it is stored, as before."""
    out = asyncio.run(_upsert("first text"))
    assert (out.outcome, out.revision) == ("published", 2)


def test_a_whitespace_only_edit_is_stored(store: _Claimed) -> None:
    """Fails when an edit only the content hash's folding hides is answered `unchanged`."""
    out = _guarded("first  text", 1)
    assert (out.outcome, out.revision) == ("published", 2)
    assert store.documents[URI].content == "first  text"


@pytest.mark.parametrize("expected", [0, 1])
def test_an_unnumbered_document_is_written_once_without_a_guard(
    store: _Claimed, expected: int
) -> None:
    """Fails when the conflict of a live document no write numbered (revision 0, which
    knowledge.get answers) tells the agent to read it again and resend, which conflicts
    forever, or when the unguarded write its note asks for does not number it."""
    store.documents[URI] = store.documents[URI].model_copy(update={"revision": 0})
    out = _guarded("second text", expected)
    assert (out.outcome, out.revision) == ("conflict", 0)
    assert out.note == mark_notes.REFUSALS["conflict_unnumbered"].format(uri=URI)
    assert asyncio.run(_upsert("second text")).revision == 1
    assert _guarded("third text", 1).outcome == "published"


def _postgres(store: _Claimed, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Postgres authority, where a writer that takes no claim (an older build's)
    moves the head between the claim's read and the commit."""
    store.postgres = True
    monkeypatch.setattr(pg, "enabled", lambda: True)
    insert_chunks = store.insert_chunks

    async def an_unclaimed_write_lands(rows: list[Any]) -> int:
        if store.documents[URI].revision == 1:
            _moves_the_head(store)
        return await insert_chunks(rows)

    monkeypatch.setattr(knowledge_repo, "insert_chunks", an_unclaimed_write_lands)


@pytest.mark.parametrize("guarded", [True, False])
def test_postgres_head_moved(
    monkeypatch: pytest.MonkeyPatch, store: _Claimed, guarded: bool
) -> None:
    """Fails when a guarded write a Postgres commit refused answers 409 instead of the
    `conflict` it is, or keeps its chunks; an unguarded one still answers 409."""
    _postgres(store, monkeypatch)
    if not guarded:
        with pytest.raises(HeadMoved):
            asyncio.run(_upsert("second text"))
        return
    out = _guarded("second text", 1)
    assert (out.outcome, out.revision, out.written) == ("conflict", 2, False)
    assert out.current is not None and out.current.revision == 2
    assert store.documents[URI].content == "theirs"
    assert "second text" not in store.live_text(URI)


def test_bulk_guarded_mixed(store: _Claimed) -> None:
    """Fails when a conflicting entry stops the others, an entry answers out of input
    order, or an entry that stored nothing is listed as written."""
    _bulk([_entry("b", "b text"), _entry("c", "c text")])
    out = _bulk(
        [
            _entry(URI, "new", 5),
            _entry("b", "b text", 1),
            _entry("c", "c changed", 1),
            _entry("d", "d text"),
        ]
    )
    assert [(o.source_uri, o.outcome, o.revision, o.written, o.conflict) for o in out.outcomes] == [
        (URI, "conflict", 1, False, True),
        ("b", "unchanged", 1, False, False),
        ("c", "published", 2, True, False),
        ("d", "published", 1, True, False),
    ]
    assert out.outcomes[0].current is not None and out.outcomes[0].current.revision == 1
    assert [o.current for o in out.outcomes[1:]] == [None, None, None]
    assert [w.source_uri for w in out.written] == ["c", "d"]
    assert out.unchanged == []
    assert store.documents[URI].content == "first text"
    assert store.documents["c"].content == "c changed"


def test_bulk_conflict_found_under_the_claims(store: _Claimed) -> None:
    """An entry whose source another write took while the batch embedded is a conflict;
    the rest are written."""
    embed_many = store.embedder.embed_many

    async def another_write_lands(texts: list[str]) -> list[list[float]]:
        if store.documents[URI].revision == 1:
            _moves_the_head(store)
        return await embed_many(texts)

    store.embedder.embed_many = another_write_lands  # type: ignore[method-assign]
    out = _bulk([_entry(URI, "new", 1), _entry("b", "b text", 0)])
    assert [(o.outcome, o.revision) for o in out.outcomes] == [("conflict", 2), ("published", 1)]
    assert store.documents[URI].content == "theirs"


def test_bulk_postgres_head_moved_drops_only_that_entry(
    monkeypatch: pytest.MonkeyPatch, store: _Claimed
) -> None:
    """Fails when one guarded entry an unclaimed writer moved refuses the whole batch, or
    its chunks stay behind."""
    _postgres(store, monkeypatch)
    out = _bulk([_entry(URI, "new", 1), _entry("b", "b text")])
    assert [(o.source_uri, o.outcome, o.revision) for o in out.outcomes] == [
        (URI, "conflict", 2),
        ("b", "published", 1),
    ]
    assert [w.source_uri for w in out.written] == ["b"]
    assert "new" not in store.live_text(URI) and store.live_text("b") == {"b text"}


def test_bulk_commit_failing_after_a_head_moved_drops_each_entry_once(
    monkeypatch: pytest.MonkeyPatch, store: _Claimed
) -> None:
    """Fails when a commit that fails once it left out a guarded entry an unclaimed writer
    moved retires that entry's chunks a second time."""
    _postgres(store, monkeypatch)
    insert_many = documents_repo.insert_many
    commits = 0

    async def the_second_commit_fails(rows: list[Any], **kw: Any) -> int:
        nonlocal commits
        commits += 1
        if commits == 2:
            raise RuntimeError("the commit was cut off")
        return await insert_many(rows, **kw)

    monkeypatch.setattr(documents_repo, "insert_many", the_second_commit_fails)
    before = len(store.own_retirements)
    with pytest.raises(RuntimeError):
        _bulk([_entry(URI, "new", 1), _entry("b", "b text")])
    assert [uri for uri, _ in store.own_retirements[before:]] == [URI, "b"]
    assert "new" not in store.live_text(URI) and store.live_text("b") == set()


def test_bulk_postgres_head_moved_under_an_unguarded_entry_refuses(
    monkeypatch: pytest.MonkeyPatch, store: _Claimed
) -> None:
    _postgres(store, monkeypatch)
    with pytest.raises(HeadMoved):
        _bulk([_entry(URI, "new"), _entry("b", "b text", 0)])
    assert store.live_text("b") == set()


def _delete(uri: str = URI, expected: int | None = None) -> Any:
    body = KnowledgeDeleteInput(org="o", namespace="n", source_uri=uri, expected_revision=expected)
    return asyncio.run(kh.handle_knowledge_delete(body))


def test_guarded_delete(store: _Claimed) -> None:
    """Fails when a delete naming a revision that is not live deletes the document."""
    stale = _delete(expected=3)
    assert (stale.outcome, stale.revision, stale.deleted, stale.conflict) == (
        "conflict",
        1,
        False,
        True,
    )
    assert stale.current is not None and stale.current.revision == 1
    assert store.documents[URI].superseded_at is None
    assert _delete(expected=0).outcome == "conflict"
    nothing = _delete("nothing-here", expected=3)
    assert (nothing.outcome, nothing.revision, nothing.conflict) == ("unchanged", 0, False)
    named = _delete(expected=1)
    assert (named.outcome, named.revision, named.deleted) == ("deleted", 0, True)
    assert store.documents[URI].superseded_at is not None


def _postgres_at_the_row(store: _Claimed, monkeypatch: pytest.MonkeyPatch) -> None:
    """`_postgres` for a write that stores no chunks: the unclaimed write lands as the
    document row is committed."""
    store.postgres = True
    monkeypatch.setattr(pg, "enabled", lambda: True)
    insert_many = store.insert_many

    async def an_unclaimed_write_lands(rows: list[Any], **kw: Any) -> int:
        _moves_the_head(store)
        return await insert_many(rows, **kw)

    monkeypatch.setattr(documents_repo, "insert_many", an_unclaimed_write_lands)


def _recorded(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The kinds of the governance records written to the Postgres outbox from now on."""
    recorded: list[str] = []

    async def insert_pg(rows: list[dict[str, Any]], *, conn: Any) -> None:
        recorded.extend(r["kind"] for r in rows)

    monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
    return recorded


def test_guarded_delete_postgres_head_moved(
    monkeypatch: pytest.MonkeyPatch, store: _Claimed
) -> None:
    """Fails when a delete whose tombstone commit the moved head refused deletes the
    document or writes a governance record: replaying the record would delete a document
    the call kept."""
    _postgres_at_the_row(store, monkeypatch)
    recorded = _recorded(monkeypatch)
    out = _delete(expected=1)
    assert (out.outcome, out.revision, out.deleted) == ("conflict", 2, False)
    with pytest.raises(HeadMoved):
        _delete()
    assert store.documents[URI].superseded_at is None
    assert recorded == []


@pytest.mark.parametrize("leftovers", [False, True])
def test_bulk_delete_postgres_head_moved(
    monkeypatch: pytest.MonkeyPatch, store: _Claimed, leftovers: bool
) -> None:
    """Fails when a bulk delete whose tombstones' commit the moved head refused deletes the
    document, or writes a governance record although nothing went before the refusal:
    replaying it would delete a document the call kept. The leftover chunks of a deleted
    source it retired first keep the record."""
    if leftovers:
        _guarded("b text", 0, uri="b")
        _delete("b")
        store.retired = {pair for pair in store.retired if pair[0] != "b"}
    _postgres_at_the_row(store, monkeypatch)
    recorded = _recorded(monkeypatch)
    body = KnowledgeBulkDeleteInput(org="o", namespace="n", source_uris=[URI, "b"])
    with pytest.raises(HeadMoved):
        asyncio.run(kh.handle_knowledge_bulk_delete(body))
    assert store.documents[URI].superseded_at is None
    assert recorded == (["knowledge.bulk_delete"] if leftovers else [])


@pytest.mark.parametrize("bulk", [False, True])
def test_a_delete_with_no_tombstone_records_before_it_retires_orphans(
    monkeypatch: pytest.MonkeyPatch, store: _Claimed, bulk: bool
) -> None:
    """Fails when, under the Postgres authority, a delete of a source with no document row
    retires its chunks before its governance record is written: no tombstone commit
    carries the record, so it went on the way out, after the chunks, and a crash in
    between left the removal unrecorded."""
    _postgres_at_the_row(store, monkeypatch)
    log: list[str] = []

    async def insert_pg(rows: list[dict[str, Any]], *, conn: Any) -> None:
        log.extend(r["kind"] for r in rows)

    async def active_for_doc(*_a: Any, **_k: Any) -> int:
        return 2

    async def active_by_uri(_org: str, _ns: str, uris: list[str], **_k: Any) -> dict[str, int]:
        return dict.fromkeys(uris, 2)

    async def retire_orphans(_org: str, _ns: str, uris: list[str], _now: Any) -> dict[str, int]:
        log.extend("orphans retired" for _ in uris)
        return dict.fromkeys(uris, 2)

    monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", active_for_doc)
    monkeypatch.setattr(knowledge_repo, "count_active_by_uri", active_by_uri)
    monkeypatch.setattr(kh, "_retire_orphans", retire_orphans)
    if bulk:
        body = KnowledgeBulkDeleteInput(org="o", namespace="n", source_uris=["orphan"])
        asyncio.run(kh.handle_knowledge_bulk_delete(body))
    else:
        assert _delete("orphan").deleted
    path = "knowledge.bulk_delete" if bulk else "knowledge.delete"
    assert log == [path, "orphans retired"]


def _metadata(**edit: Any) -> Any:
    body = KnowledgeUpdateMetadataInput(org="o", namespace="n", source_uri=URI, **edit)
    return asyncio.run(kh.handle_knowledge_update_metadata(body))


def test_guarded_update_metadata(store: _Claimed) -> None:
    """Fails when an edit naming a revision that is not live is stored, or when a call
    with nothing to change answers `conflict` instead of `unchanged`."""
    before = _stored(store)
    stale = _metadata(title="New", expected_revision=3)
    assert (stale.outcome, stale.revision, stale.updated, stale.conflict) == (
        "conflict",
        1,
        False,
        True,
    )
    assert stale.current is not None and stale.current.revision == 1
    assert (stale.title, stale.tags) == ("T", [])
    same = _metadata(title="T", expected_revision=3)
    assert (same.outcome, same.revision, same.conflict, same.current) == (
        "unchanged",
        1,
        False,
        None,
    )
    reindex = _metadata(reindex=True, expected_revision=3)
    assert (reindex.outcome, reindex.chunks_reindexed) == ("conflict", 0)
    assert _stored(store) == before and store.documents[URI].title == "T"
    named = _metadata(title="New", expected_revision=1)
    assert (named.outcome, named.revision, named.updated) == ("updated", 1, True)
    assert store.documents[URI].title == "New"


def test_a_settled_update_metadata_echoes_the_documents_automatic_anchors(
    store: _Claimed,
) -> None:
    """Fails when an answer that stored nothing says automatic anchors are on for a
    document whose own switch turned them off."""
    store.documents[URI] = store.documents[URI].model_copy(update={"auto_anchors_off": 1})
    stale = _metadata(title="New", expected_revision=3)
    same = _metadata(title="T", expected_revision=3)
    assert [(a.outcome, a.auto_anchors) for a in (stale, same)] == [
        ("conflict", False),
        ("unchanged", False),
    ]


@pytest.mark.parametrize("ingested", [False, True])
@pytest.mark.parametrize("guarded", [True, False])
def test_guarded_update_metadata_postgres_head_moved(
    monkeypatch: pytest.MonkeyPatch, store: _Claimed, guarded: bool, ingested: bool
) -> None:
    """Fails when a guarded edit a Postgres commit refused answers 409 instead of the
    `conflict` it is, or when an ingested document keeps the datasets the edit carried to
    the version that did not land; an unguarded one still answers 409."""
    carried: list[tuple[list[str], int]] = []
    forgotten: list[tuple[list[str], int]] = []
    if ingested:

        async def carry(org: str, ns: str, uri: str, from_version: int, to: int) -> None:
            carried.append(([uri], to))

        async def forget(org: str, ns: str, uris: list[str], *, only: int) -> None:
            forgotten.append((uris, only))

        held = store.documents[URI]
        store.documents[URI] = held.model_copy(update={"ingestion_id": "job-1"})
        monkeypatch.setattr(datasets, "carry", carry)
        monkeypatch.setattr(datasets_repo, "forget", forget)
    _postgres_at_the_row(store, monkeypatch)
    if guarded:
        out = _metadata(title="New", expected_revision=1)
        assert (out.outcome, out.revision, out.updated, out.conflict) == (
            "conflict",
            2,
            False,
            True,
        )
        assert out.current is not None and out.current.revision == 2
    else:
        with pytest.raises(HeadMoved):
            _metadata(title="New")
    assert (store.documents[URI].revision, store.documents[URI].title) == (2, "T")
    assert forgotten == carried and len(carried) == ingested


def test_source_locks_refuse_before_any_current(store: _Claimed) -> None:
    """Fails when a writer that may not change a sync-written document's `source_*`
    metadata is answered a `conflict`: the lock refuses first, so the refusal is the
    same whatever revision the write names."""
    held = store.documents[URI]
    synced = {"actor": SYNC_WORKER_ACTOR, "metadata": json.dumps({"source_revision": "r1"})}
    store.documents[URI] = held.model_copy(update=synced)
    with pytest.raises(ValidationError) as refused:
        _guarded("first text", 5, metadata={"source_revision": "r2"})
    assert refused.value.to_detail()["code"] == "SOURCE_METADATA_LOCKED"
