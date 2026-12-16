"""`knowledge.source.worker.put`'s `tags` and `modified_at`: a reader's tags are stored
after the three tags that mark a copy as its source's and can forge none of them, and a
source date outside the range a document stores is left out while the copy is written.
The registry, the lease table and the documents are in memory."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pydantic
import pytest

from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerPutInput
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import documents as documents_repo
from tests.unit import test_source_worker_ops as ops
from tests.unit.principals import acting_as
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture


def _fixed(src: Any) -> list[str]:
    return ["source-kind:design_doc", "source:notes", f"source-id:{src.source_id}"]


def test_reader_tags_join_the_three_fixed_tags(world: ops._World, library: ops._Library) -> None:
    """Fails when a reader's tags are not stored, are stored before or in place of the
    copy's own three, or an upload without tags stores anything but those three."""
    src = world.assign()
    claim = ops._claim().claim
    sent = ["label:tides", "state:open", "Harbour notes"]
    assert ops._put(claim, ops._upload(tags=sent)).status == "stored"
    assert library.docs[assigned_uri(src.source_id, "page-1")]["tags"] == [*_fixed(src), *sent]
    assert ops._put(claim, ops._upload("page-2")).status == "stored"
    assert library.docs[assigned_uri(src.source_id, "page-2")]["tags"] == _fixed(src)


def test_a_reader_tag_with_a_reserved_prefix_is_refused(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when a tag that reads as one of a copy's three marks, in any case, is
    stored, or the refusal repeats the tag."""
    src = world.assign()
    claim = ops._claim().claim
    assert ops._put(claim, ops._upload("page-0")).status == "stored"  # the sentinel
    writes = library.writes
    for forged in (
        "source:quay-ledger",
        "source-id:quay-ledger",
        "source-kind:quay-ledger",
        "SOURCE:quay-ledger",
        "Source-Id:quay-ledger",
    ):
        refused = ops._refused(
            lambda forged=forged: ops._put(claim, ops._upload(tags=["label:tides", forged])),
            "VALIDATION_FAILED",
        )
        assert refused.status_code == 422
        assert "quay-ledger" not in str(refused.to_detail())
    assert library.writes == writes
    assert assigned_uri(src.source_id, "page-1") not in library.docs
    # A tag that only holds a reserved word is a reader's own.
    assert ops._put(claim, ops._upload(tags=["resource:quay", "sourced"])).status == "stored"


def test_more_than_32_tags_or_a_tag_over_64_characters_is_refused(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when an upload with 33 tags, an empty tag or a tag of 65 characters is
    stored, the refusal repeats a tag, or 32 tags of 64 characters are refused."""
    src = world.assign()
    claim = ops._claim().claim
    most = [f"label-{n:02d}-".ljust(64, "x") for n in range(32)]
    assert ops._put(claim, ops._upload("page-0", tags=most)).status == "stored"
    assert library.docs[assigned_uri(src.source_id, "page-0")]["tags"][3:] == most
    writes = library.writes
    for bad in ([*most, "quay-ledger"], ["quay-ledger" + "x" * 54], ["quay-ledger", ""]):
        with pytest.raises(pydantic.ValidationError) as invalid:
            ops._put(claim, ops._upload(tags=bad))
        assert "quay-ledger" not in str(invalid.value)
    assert library.writes == writes


def test_a_date_outside_the_range_is_not_stored_and_the_document_is(
    world: ops._World, library: ops._Library
) -> None:
    """Fails when a source date before 1970 or from 2100 on refuses the upload or is
    stored, or a date inside the range is not stored in UTC."""
    src = world.assign()
    claim = ops._claim().claim

    def stored(document_id: str, modified_at: str) -> dict[str, Any]:
        assert ops._put(claim, ops._upload(document_id, modified_at=modified_at)).status == "stored"
        row = library.docs[assigned_uri(src.source_id, document_id)]
        assert row["content"] == ops.TEXT
        metadata: dict[str, Any] = json.loads(row["metadata"])
        return metadata

    for n, odd in enumerate(
        (
            "1969-12-31T23:59:59+00:00",
            "2100-01-01T00:00:00+00:00",
            "0001-01-01T00:00:00+05:00",
            "9999-12-31T23:59:59-05:00",
        )
    ):
        assert "source_modified_at" not in stored(f"odd-{n}", odd), odd
    for n, (sent, kept) in enumerate(
        (
            ("1970-01-01T00:00:00+00:00", "1970-01-01T00:00:00+00:00"),
            ("2099-12-31T23:59:59+00:00", "2099-12-31T23:59:59+00:00"),
            ("2026-02-27T10:00:00+02:00", "2026-02-27T08:00:00+00:00"),
        )
    ):
        assert stored(f"dated-{n}", sent)["source_modified_at"] == kept, sent


def test_the_put_has_no_author_field() -> None:
    """Fails when the put's input gains a field for a document's author: an author is
    part of the document's text."""
    assert not [name for name in KnowledgeSourceWorkerPutInput.model_fields if "author" in name]


def test_eight_puts_of_one_document_with_different_tags_leave_one_live_version(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when eight uploads of one document sent at once leave two versions live, or
    a live version whose tags, text or chunks are a mix of two uploads. The eight are in
    their chunk insert together, and their document rows land newest first."""
    src = world.assign()
    claim = ops._claim().claim
    uri = assigned_uri(src.source_id, "page-1")
    versions: list[int] = []
    chunk_rows: list[dict[str, Any]] = []
    inside = most = 0

    async def insert_one(row: Any, **_: Any) -> None:
        # The upload of revision r<n> waits 8 - n steps, so the last one sent lands first.
        for _step in range(8 - int(json.loads(row["metadata"])["source_revision"][1:])):
            await asyncio.sleep(0)
        # As ReplacingMergeTree(version) reads it: the highest version is the live row.
        library.writes += 1
        versions.append(int(row["version"]))
        held = library.docs.get(row["source_uri"])
        if held is None or int(held["version"]) < int(row["version"]):
            library.docs[row["source_uri"]] = dict(row)

    async def insert_chunks(batch: Any, *, ch: Any = None) -> int:
        nonlocal inside, most
        inside += 1
        most = max(most, inside)
        await asyncio.sleep(0)  # the other uploads reach their chunk insert
        inside -= 1
        chunk_rows.extend(dict(row) for row in batch)
        return await library.insert_chunks(batch, ch=ch)

    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    monkeypatch.setattr(knowledge_repo, "insert_chunks", insert_chunks)
    uploads = [
        ops._upload(
            text=f"{ops.TEXT} Upload {n} of the quay's table.",
            revision=f"r{n}",
            tags=[f"upload:{n}", f"state:{n % 2}"],
        )
        for n in range(8)
    ]
    scope = {"org": ops.ORG, "namespace": ops.HOME, "name": "notes", "claim": claim}

    async def send() -> list[Any]:
        with acting_as(ops._worker()):
            return await asyncio.gather(
                *(
                    turns.handle_knowledge_source_worker_put(
                        KnowledgeSourceWorkerPutInput(**scope, **upload)
                    )
                    for upload in uploads
                )
            )

    assert [answer.status for answer in asyncio.run(send())] == ["stored"] * 8
    assert most == 8  # the sentinel: the uploads overlapped
    # Eight versions of one address, landed newest first, and one of them the live row.
    assert len(set(versions)) == 8 and versions == sorted(versions, reverse=True)
    assert library.copies(src.source_id) == [uri]
    live = library.docs[uri]
    assert live["version"] == max(versions)
    won = [upload for upload in uploads if upload["payload"] == live["content"]]
    assert len(won) == 1
    assert live["tags"] == [*_fixed(src), *won[0]["tags"]]
    assert json.loads(live["metadata"])["source_revision"] == won[0]["revision"]
    current = [row for row in chunk_rows if row["doc_version"] == live["version"]]
    assert current and all(row["tags"] == live["tags"] for row in current)
    assert (uri, live["version"]) in library.chunked
