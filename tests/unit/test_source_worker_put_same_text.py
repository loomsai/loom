"""`knowledge.source.worker.put` of a new revision of a document whose title, text and
tags are those of its searchable copy: the put writes the copy's document row with the
upload's revision and keeps its chunks, their embeddings and the date the text last
changed. A copy that is not searchable, or whose title, text or tags differ, is written
whole. The registry, the lease table and the documents are in memory."""

from __future__ import annotations

import asyncio
import contextvars
import json
from typing import Any

import pytest

from server.core.hashing import sha256_document_text
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerPutInput
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.store import documents as documents_repo
from tests.unit import test_source_worker_ops as ops
from tests.unit.principals import acting_as
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

DATED = "2026-02-27T10:00:00+02:00"
STORED_DATE = "2026-02-27T08:00:00+00:00"
MOVED = "https://pages.example.com/harbour/tide-tables"
# The index of the upload a task sends, when the uploads are sent at once.
_UPLOAD: contextvars.ContextVar[int] = contextvars.ContextVar("upload")


def _first(
    library: ops._Library, src: Any, claim: str, **fields: Any
) -> tuple[str, dict[str, Any]]:
    """The address and the row of `page-1` once its first revision is uploaded: the
    sentinel of every case, one chunk set and one row."""
    assert ops._put(claim, ops._upload(**fields)).status == "stored"
    uri = assigned_uri(src.source_id, "page-1")
    assert (library.writes, library.embedder.calls) == (2, 1)
    return uri, dict(library.docs[uri])


def _chunk_sets(library: ops._Library, uri: str) -> list[int]:
    """The document versions the live chunk sets of `uri` were written at."""
    return sorted(version for at, version in library.chunked if at == uri)


def test_a_new_revision_of_the_same_text_embeds_nothing_and_writes_no_chunk(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when a new revision of a document whose title, text and tags did not
    change is embedded again, writes a chunk row or more than one document row, or is
    answered `stored`."""
    src = world.assign()
    claim = ops._claim().claim
    uri, first = _first(library, src, claim)
    answer = ops._put(claim, ops._upload(revision="r2"))
    assert (answer.status, answer.source_uri) == ("unchanged", uri)
    assert library.embedder.calls == 1
    assert _chunk_sets(library, uri) == [first["version"]]
    assert library.writes == 3  # the first upload's chunks and row, and one row more
    assert library.copies(src.source_id) == [uri]


def test_the_row_carries_the_new_revision_and_the_old_date(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when the row a same-text upload writes does not name the upload's revision
    and link, takes the upload's date in place of the one the copy holds, gains a date
    the copy never had, or differs from the copy in any other column but its version."""
    src = world.assign()
    claim = ops._claim().claim
    sent = ["label:tides", "state:open"]
    uri, first = _first(library, src, claim, tags=sent, modified_at=DATED, source_link=ops.LINK)
    again = ops._upload(
        revision="r2", tags=sent, modified_at="2026-03-01T09:30:00+00:00", source_link=MOVED
    )
    assert ops._put(claim, again).status == "unchanged"
    row = library.docs[uri]
    assert json.loads(row["metadata"]) == {
        "source_kind": "mcp",
        "source_reader": "pages",
        "source_name": "notes",
        "source_revision": "r2",
        "source_document_id": "page-1",
        "source_link": MOVED,
        "source_modified_at": STORED_DATE,
        "source_worker_subject": ops.WORKER,
        "ingested_from": "page-1",
        "ingested_format": "markdown",
    }
    assert row["version"] > first["version"]
    carried = [column for column in first if column not in ("metadata", "version")]
    assert {c: row[c] for c in carried} == {c: first[c] for c in carried}
    assert (row["content"], row["revision"], row["actor"], row["source_class"]) == (
        ops.TEXT,
        1,
        domain.SYNC_WORKER_ACTOR,
        "imported",
    )
    assert row["tags"][3:] == sent
    # A copy uploaded without a date takes none from a later upload of the same text.
    assert ops._put(claim, ops._upload("page-2")).status == "stored"
    assert ops._put(claim, ops._upload("page-2", revision="r2", modified_at=DATED)).status == (
        "unchanged"
    )
    undated = json.loads(library.docs[assigned_uri(src.source_id, "page-2")]["metadata"])
    assert undated["source_revision"] == "r2" and "source_modified_at" not in undated


def test_the_next_turn_skips_the_document_at_its_new_revision(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when the next turn's page of stored copies does not list the copy as
    searchable at the upload's revision with its stored hash, so that a worker would
    fetch the document again, or when the same upload repeated writes a second row."""
    src = world.assign()
    claim = ops._claim().claim
    uri, first = _first(library, src, claim)
    assert ops._put(claim, ops._upload(revision="r2")).status == "unchanged"
    ops._done(claim)
    world.tick(ops.INTERVAL)
    following = ops._claim().claim
    (item,) = ops._stored(following).items
    assert (item.document_id, item.revision, item.searchable, item.content_sha256) == (
        "page-1",
        "r2",
        True,
        first["content_sha256"],
    )
    writes = library.writes
    assert ops._put(following, ops._upload(revision="r2")).status == "unchanged"
    assert library.writes == writes and library.embedder.calls == 1
    assert library.copies(src.source_id) == [uri]


def test_a_changed_text_is_still_rewritten(world: ops._World, library: ops._Library) -> None:
    """Fails when a new revision whose text or whose title changed keeps the old
    chunks, or is answered `unchanged`."""
    src = world.assign()
    claim = ops._claim().claim
    uri, first = _first(library, src, claim)
    longer = ops.TEXT + " Low water follows six hours later."
    assert ops._put(claim, ops._upload(text=longer, revision="r2")).status == "stored"
    second = dict(library.docs[uri])
    assert (second["content"], second["revision"]) == (longer, 2)
    assert library.embedder.calls == 2 and (uri, second["version"]) in library.chunked
    # The hash a copy is compared by covers its title: a new title alone is new text.
    retitled = ops._upload(text=longer, revision="r3", title="Tide tables of the quay")
    assert ops._put(claim, retitled).status == "stored"
    third = library.docs[uri]
    assert (third["title"], third["revision"]) == ("Tide tables of the quay", 3)
    assert library.embedder.calls == 3 and (uri, third["version"]) in library.chunked
    assert first["version"] < second["version"] < third["version"]


def test_a_title_that_differs_only_in_spacing_is_rewritten(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when a new revision whose title differs from the copy's only in what the
    content hash folds keeps the old title, or is answered `unchanged`."""
    src = world.assign()
    claim = ops._claim().claim
    uri, first = _first(library, src, claim)
    respaced = "Tide  tables"
    assert sha256_document_text(f"{respaced}\n{ops.TEXT}") == first["content_sha256"]
    assert ops._put(claim, ops._upload(revision="r2", title=respaced)).status == "stored"
    row = library.docs[uri]
    assert (row["title"], row["revision"]) == (respaced, 2)
    assert library.embedder.calls == 2 and (uri, row["version"]) in library.chunked


def test_a_title_stored_cleaned_still_keeps_the_chunks(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when a title the put stores in another form than it was sent makes a new
    revision of the same document a whole rewrite."""
    src = world.assign()
    claim = ops._claim().claim
    sent = "  Tide\ttables\x07 " + "x" * 600
    uri, first = _first(library, src, claim, title=sent)
    assert first["title"] != sent
    assert ops._put(claim, ops._upload(revision="r2", title=sent)).status == "unchanged"
    assert library.embedder.calls == 1 and library.writes == 3
    assert _chunk_sets(library, uri) == [first["version"]]


def test_changed_tags_alone_rewrite(world: ops._World, library: ops._Library) -> None:
    """Fails when a new revision of the same text whose tags differ keeps the chunks
    that carry the old tags: a reader that starts or stops sending tags, or changes
    one, has them stored on the row and on every chunk."""
    src = world.assign()
    claim = ops._claim().claim
    uri, _ = _first(library, src, claim)
    fixed = library.docs[uri]["tags"]
    embedded = 1
    for revision, sent in (("r2", ["label:tides"]), ("r3", ["label:moon"]), ("r4", [])):
        assert ops._put(claim, ops._upload(revision=revision, tags=sent)).status == "stored"
        embedded += 1
        row = library.docs[uri]
        assert row["tags"] == [*fixed, *sent] and library.embedder.calls == embedded
        assert (uri, row["version"]) in library.chunked
        assert json.loads(row["metadata"])["source_revision"] == revision


def test_a_copy_that_is_not_searchable_is_rewritten(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when a copy whose chunks never landed, which no search can find, is
    written as its row alone on a new revision of the same text."""
    src = world.assign()
    claim = ops._claim().claim
    uri, _ = _first(library, src, claim)
    library.chunked.clear()  # the document row landed and its chunks did not
    assert ops._stored(claim).items[0].searchable is False
    assert ops._put(claim, ops._upload(revision="r2")).status == "stored"
    assert library.embedder.calls == 2
    assert (uri, library.docs[uri]["version"]) in library.chunked
    (item,) = ops._stored(claim).items
    assert (item.revision, item.searchable) == ("r2", True)


@pytest.mark.parametrize("moved", ["another_holder", "lapsed", "row_rewritten"])
def test_a_turn_that_lost_its_claim_writes_no_row(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch, moved: str
) -> None:
    """Fails when a same-text upload whose turn ended after the put proved it, while it
    read the copy, still writes the copy's row."""
    src = world.assign()
    claim = ops._claim().claim
    uri, first = _first(library, src, claim)  # the sentinel: a put of this turn lands
    lease = domain.turn_lease_name(ops.ORG, ops.HOME, "notes")
    read = documents_repo.get_one
    reads = 0

    async def then_the_turn_ends(*args: Any, **kwargs: Any) -> Any:
        nonlocal reads
        reads += 1
        row = await read(*args, **kwargs)
        if moved == "another_holder":
            world.leases[lease] = ("ws:" + "0" * 64, world.now, ops.BOUND)
        elif moved == "lapsed":
            world.tick(ops.BOUND + 1)
        else:
            world.write(world.rows["notes"])
        return row

    monkeypatch.setattr(documents_repo, "get_one", then_the_turn_ends)
    ops._refused(lambda: ops._put(claim, ops._upload(revision="r2")), "CLAIM_LOST")
    assert reads == 1  # the turn was proved, and ended while the copy was read
    assert library.writes == 2 and library.docs[uri] == first
    assert library.embedder.calls == 1
    # A rewritten row ended the turn: its lease is given up for whoever retired the
    # source. A lease another claim took is not this turn's to release.
    assert (lease in world.leases) is (moved != "row_rewritten")


def test_two_uploads_of_one_document_at_two_revisions_leave_one_live_version(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when eight uploads of one unchanged document, sent at once under two
    revisions, write a chunk row, embed the text, leave a second chunk set live, or
    leave a live row that is not the newest one written or that mixes two uploads. The
    eight have read the copy before any of them writes, and their rows land newest
    first."""
    src = world.assign()
    claim = ops._claim().claim
    uri, first = _first(library, src, claim)
    uploads = [
        ops._upload(revision=("r2", "r3")[n % 2], source_link=f"{ops.LINK}-{n}") for n in range(8)
    ]
    # Each row written: its version, and the revision and the link of its upload.
    written: list[tuple[int, str, str]] = []
    reading = most = 0
    read = documents_repo.get_one
    # Each upload's read of the copy waits until all of them are reading it: the uploads
    # are screened in threads, so they reach their reads in any order. They go on in the
    # order sent, so the versions they take from the clock rise in that order.
    all_reading = asyncio.Event()
    let_go = [asyncio.Event() for _ in uploads]

    async def get_one(*args: Any, **kwargs: Any) -> Any:
        nonlocal reading, most
        reading += 1
        most = max(most, reading)
        if reading == len(let_go):
            all_reading.set()
        await let_go[_UPLOAD.get()].wait()
        reading -= 1
        return await read(*args, **kwargs)

    async def insert_one(row: Any, **_: Any) -> None:
        metadata = json.loads(row["metadata"])
        # Upload n waits 8 - n steps, so the last one sent lands first.
        for _step in range(8 - int(metadata["source_link"].rsplit("-", 1)[1])):
            await asyncio.sleep(0)
        # As ReplacingMergeTree(version) reads it: the highest version is the live row.
        library.writes += 1
        written.append((int(row["version"]), metadata["source_revision"], metadata["source_link"]))
        if int(library.docs[row["source_uri"]]["version"]) < int(row["version"]):
            library.docs[row["source_uri"]] = dict(row)

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    scope = {"org": ops.ORG, "namespace": ops.HOME, "name": "notes", "claim": claim}

    async def put(n: int, upload: dict[str, Any]) -> Any:
        _UPLOAD.set(n)
        return await turns.handle_knowledge_source_worker_put(
            KnowledgeSourceWorkerPutInput(**scope, **upload)
        )

    async def send() -> list[Any]:
        with acting_as(ops._worker()):
            answers = asyncio.gather(*(put(n, upload) for n, upload in enumerate(uploads)))
            # Bounded, and cut short by an upload that fails before its read: an upload
            # that never reads the copy fails the sentinel below.
            reads: asyncio.Future[Any] = asyncio.create_task(all_reading.wait())
            await asyncio.wait({answers, reads}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
            reads.cancel()
            for each in let_go:
                each.set()
            return await answers

    assert [answer.status for answer in asyncio.run(send())] == ["unchanged"] * 8
    assert most == 8  # the sentinel: every upload read the copy before one wrote
    # No chunk and no embedding: eight rows, of eight versions above the copy's.
    assert library.embedder.calls == 1 and library.writes == 2 + 8
    assert _chunk_sets(library, uri) == [first["version"]]
    versions = [version for version, _, _ in written]
    assert len(set(versions)) == 8 and min(versions) > first["version"]
    assert versions == sorted(versions, reverse=True)  # landed newest first
    assert sorted(revision for _, revision, _ in written) == ["r2"] * 4 + ["r3"] * 4
    # One live version: the newest row written, one upload's whole, over the one chunk
    # set.
    assert library.copies(src.source_id) == [uri]
    live = library.docs[uri]
    assert live["version"] == max(versions)
    metadata = json.loads(live["metadata"])
    assert (live["version"], metadata["source_revision"], metadata["source_link"]) in written
    assert (live["content"], live["tags"], live["revision"]) == (
        first["content"],
        first["tags"],
        first["revision"],
    )
    (item,) = ops._stored(claim).items
    assert (item.revision, item.searchable) == (metadata["source_revision"], True)
