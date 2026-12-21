"""`knowledge.source.worker.stored` with `document_ids`: a turn reads the source's copies
of the documents it names at their addresses, and no other copy. The statement is
checked as the store sends it; the registry, the lease table and the documents of the
handler tests are in memory."""

from __future__ import annotations

import asyncio
import json

import pydantic
import pytest

from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_prefix, assigned_uri
from server.knowledge.store import sources as source_store
from tests.unit import test_source_worker_ops as ops
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

SOURCE_ID = "00000000-0000-0000-0000-000000000001"


def test_ids_are_read_as_key_points_inside_the_sources_range(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when the statement has no `source_uri IN`, leaves `(org, namespace)`, the
    source's own range or the sync's actor, reads with no `LIMIT`, or when the op asks
    for anything but the addresses its turn's source gives the ids."""
    held = assigned_uri(SOURCE_ID, "page-1")
    row = {
        "source_uri": held,
        "document_id": "page-1",
        "source_revision": "r1",
        "content_sha256": "ab" * 32,
        "searchable": 1,
        "access_checked_at": "",
    }
    ch = RecordingCH().on("FROM loom.documents", [row])
    asked = [assigned_uri(SOURCE_ID, "page-2"), held, held]
    found = asyncio.run(source_store.assigned_stored_at(ops.ORG, ops.HOME, SOURCE_ID, asked, ch=ch))
    assert found == [{**row, "searchable": True}]
    (statement,) = ch.statements()
    documents = statement.sql.split("FROM loom.documents FINAL", 1)[1]
    for predicate in (
        "WHERE org = {org:String} AND namespace = {ns:String}",
        "startsWith(source_uri, {prefix:String})",
        "actor = {actor:String} AND superseded_at IS NULL",
        "source_uri IN {uris:Array(String)}",
        "LIMIT {limit:UInt32}",
    ):
        assert predicate in documents, predicate
    # The chunks are read at the same addresses, not over the source's range.
    chunks = statement.sql.split("FROM loom.chunks WHERE ", 1)[1]
    assert chunks.startswith(
        "org = {org:String} AND namespace = {ns:String} AND source_uri IN {uris:Array(String)}"
    )
    assert "source_uri >" not in statement.sql
    assert statement.params == {
        "org": ops.ORG,
        "ns": ops.HOME,
        "prefix": assigned_prefix(SOURCE_ID),
        "actor": domain.SYNC_WORKER_ACTOR,
        "uris": sorted(set(asked)),
        "limit": 2,
    }
    # No address asked for sends no statement.
    assert (
        asyncio.run(source_store.assigned_stored_at(ops.ORG, ops.HOME, SOURCE_ID, [], ch=ch)) == []
    )
    assert len(ch.statements()) == 1

    # The op: each id is one address of the turn's own source, a repeated id one read.
    src = world.assign()
    claim = ops._claim().claim
    library.seed(src.source_id, "page-1")
    library.seed(src.source_id, "page-3")
    page = ops._stored(claim, document_ids=["page-2", "page-1", "page-1"])
    assert [(i.document_id, i.revision, i.searchable) for i in page.items] == [
        ("page-1", "r1", True)
    ]
    assert page.next == "" and len(page.items[0].content_sha256) == 64
    assert library.stored_at_reads == [
        (src.source_id, sorted(assigned_uri(src.source_id, one) for one in ("page-1", "page-2")))
    ]
    assert library.stored_reads == []  # the source is not paged
    # Without ids the source is paged, as a caller that names none expects.
    assert sorted(i.document_id for i in ops._stored(claim).items) == ["page-1", "page-3"]
    assert len(library.stored_reads) == 1 and len(library.stored_at_reads) == 1


def test_an_id_of_another_source_is_not_answered(world: ops._World, library: ops._Library) -> None:
    """Fails when a turn is answered the copy another source holds of an id it names, a
    document a member wrote at one of its addresses, or a copy to a claim that is not
    the source's."""
    src, other = world.assign(), world.assign("maps")
    claims = ops._claims()
    theirs = library.seed(other.source_id, "page-9")
    library.seed(src.source_id, "page-1")
    page = ops._stored(claims["notes"], document_ids=["page-9", "page-1"])
    assert [i.document_id for i in page.items] == ["page-1"]
    # The read named no address of the other source.
    (read,) = library.stored_at_reads
    assert read[0] == src.source_id and theirs not in read[1]
    assert all(uri.startswith(assigned_prefix(src.source_id)) for uri in read[1])
    # A member's document at an address of the source is not the source's copy.
    library.docs[assigned_uri(src.source_id, "page-2")] = {
        **library.docs[assigned_uri(src.source_id, "page-1")],
        "actor": "wes",
    }
    assert ops._stored(claims["notes"], document_ids=["page-2"]).items == []
    # The other source's turn is answered its own copy, and no claim reads another's.
    theirs_page = ops._stored(claims["maps"], name="maps", document_ids=["page-9", "page-1"])
    assert [i.document_id for i in theirs_page.items] == ["page-9"]
    reads = len(library.stored_at_reads)
    ops._refused(lambda: ops._stored(claims["maps"], document_ids=["page-1"]), "CLAIM_LOST")
    ops._refused(lambda: ops._stored("w1.1.forged", document_ids=["page-1"]), "CLAIM_LOST")
    assert len(library.stored_at_reads) == reads


def test_more_than_500_ids_is_refused(world: ops._World, library: ops._Library) -> None:
    """Fails when a call names more than 500 ids, an empty id or one over the bound of a
    host id and is read, or the refusal repeats an id."""
    src = world.assign()
    claim = ops._claim().claim
    library.seed(src.source_id, "quay-ledger-0")
    full = [f"quay-ledger-{n}" for n in range(500)]
    assert [i.document_id for i in ops._stored(claim, document_ids=full).items] == ["quay-ledger-0"]
    reads = len(library.stored_at_reads)
    for bad in ([*full, "quay-ledger-500"], ["quay-ledger-0", ""], ["quay-ledger-" + "0" * 2048]):
        with pytest.raises(pydantic.ValidationError) as invalid:
            ops._stored(claim, document_ids=bad)
        assert "quay-ledger" not in str(invalid.value)
    assert len(library.stored_at_reads) == reads and library.stored_reads == []


def test_the_copies_of_named_ids_stay_under_the_byte_bound(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when the answer for ids is longer than 1,000,000 bytes, or the pages that
    follow its `next` skip or repeat a copy of an id the call names."""
    src = world.assign()
    claim = ops._claim().claim
    ids = [f"{n:04d}-" + "é" * 1000 for n in range(500)]  # about 2 KB an id, and a revision
    for document_id in ids:
        library.seed(src.source_id, document_id, revision="r" * 2048)
    library.seed(src.source_id, "not-asked")
    pages, after = [], ""
    while True:
        page = ops._stored(claim, document_ids=ids, after=after)
        pages.append(page)
        size = len(json.dumps(page.model_dump()["items"]).encode())
        assert 0 < len(page.items) and size <= 1_000_000, (len(page.items), size)
        if not page.next:
            break
        after = page.next
    assert len(pages) > 2
    seen = [item.document_id for page in pages for item in page.items]
    assert sorted(seen) == sorted(ids) and len(set(seen)) == 500
    # A page that follows reads only the addresses past its cursor.
    assert [len(read[1]) for read in library.stored_at_reads] == sorted(
        (len(read[1]) for read in library.stored_at_reads), reverse=True
    )
    assert len(library.stored_at_reads[-1][1]) < 500
    # `limit` cuts an answer for ids as it cuts a page of the source.
    small = ops._stored(claim, document_ids=ids, limit=7)
    assert len(small.items) == 7 and small.next
