"""A write of a document's text is stored whatever its content hash says.

The hash covers the title and the text with whitespace collapsed and Unicode
normalized, so two texts that differ only in spacing share it. A review binds that
hash, and it also stores the revision it read: the item says that the text was stored
again since the review only because every text write numbers a new revision. A write
path that answered "unchanged" from the hash alone would keep the old text and the old
revision, and the reviewer would never be told. The one skip on the hash is the source
worker's upload at the source revision the stored copy already names; a replacing bulk
load skips only an entry whose exact text and metadata are stored.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core.hashing import sha256_document_text
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import writes as kh
from server.knowledge.store import chunks as knowledge_repo
from tests.unit import test_knowledge_ingest as ingest_case
from tests.unit import test_source_worker_ops as worker_case
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_document_row_builder import _doc
from tests.unit.test_knowledge_ingest import world as ingest_world  # noqa: F401 — a fixture
from tests.unit.test_knowledge_writes import _Store
from tests.unit.test_source_worker_ops import library, world  # noqa: F401 — fixtures

TITLE = "Old title"
STORED = "body text"
# The same words: only the spacing and the line breaks differ.
RESPACED = "  body\t  text\r\n"
PRIOR_REVISION = 3


def _prior() -> Any:
    """The stored document: `STORED` under `TITLE`, at revision 3."""
    return _doc(revision=PRIOR_REVISION, blob_path="")


def _body(**over: Any) -> dict[str, Any]:
    return {"org": "o", "namespace": "n", "source_uri": "doc-a", "title": TITLE, **over}


def _direct(monkeypatch: pytest.MonkeyPatch, path: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """`knowledge.upsert`, `knowledge.add` or `knowledge.bulk_add` over the stored
    document: (the stored row, the row the write inserted)."""
    prior = _prior()
    store = _Store(monkeypatch, prior)

    async def live_versions(*a: Any, **kw: Any) -> dict[str, set[int]]:
        # The source's chunks are the stored version's alone: nothing else is owed.
        return {prior.source_uri: {prior.version}}

    monkeypatch.setattr(knowledge_repo, "live_versions_by_uri", live_versions)
    if path == "upsert":
        call = kh.handle_knowledge_upsert(KnowledgeUpsertInput(**_body(content=RESPACED)))
    elif path == "add":
        call = kh.handle_knowledge_add(KnowledgeAddInput(**_body(content=RESPACED)))
    else:
        entry = {"source_uri": "doc-a", "title": TITLE, "content": RESPACED}
        entry |= {"description": prior.description, "tags": list(prior.tags), "metadata": {"k": 1}}
        call = kh.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput(
                org="o", namespace="n", entries=[entry], replace=path == "bulk_add_replace"
            )
        )
    asyncio.run(call)
    assert len(store.documents) == 1, "the write stored no document row"
    stored = {"content": prior.content, "content_sha256": prior.content_sha256}
    return {**stored, "revision": prior.revision}, store.documents[0]


def _ingested(request: pytest.FixtureRequest) -> tuple[dict[str, Any], dict[str, Any]]:
    """Two ingests of one source whose files differ only in spacing: (the first
    publish's row, the second's)."""
    held = request.getfixturevalue("ingest_world")
    first = b"# Runbook\n\nStep one.\nStep two.\n"
    again = b"# Runbook\n\nStep one.    \n    Step two.\n"
    for data in (first, again):
        upload = ingest_case._upload(held, data, "runbook.md")
        assert ingest_case._run(held, ingest_case._ingest(held, upload)) == "ready"
    assert len(held.documents) == 2, "the second publish stored no document row"
    return held.documents[0], held.documents[1]


def _uploaded(request: pytest.FixtureRequest) -> tuple[dict[str, Any], dict[str, Any]]:
    """Two uploads of one document by a source worker, the second at another source
    revision with the text spaced otherwise: (the first copy's row, the second's)."""
    held = request.getfixturevalue("library")
    request.getfixturevalue("world").assign()
    claim = worker_case._claim().claim
    respaced = worker_case.TEXT.replace("\n\n", "\n\n\n").replace(" is ", "  is ")
    uploaded = worker_case._put(claim)
    assert uploaded.status == "stored"
    first = dict(held.docs[uploaded.source_uri])
    answer = worker_case._put(claim, worker_case._upload(text=respaced, revision="r2"))
    assert answer.status == "stored"
    return first, held.docs[uploaded.source_uri]


@pytest.mark.parametrize(
    "path", ["upsert", "add", "bulk_add", "bulk_add_replace", "ingest_publish", "worker_put"]
)
def test_a_text_that_differs_only_in_whitespace_is_written(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, path: str
) -> None:
    """Each text write over a stored document with the same content hash and another
    exact text stores a new row at the next revision, holding the text as it was sent.
    It fails when a write path answers "unchanged" from the collapsed hash alone."""
    if path == "ingest_publish":
        stored, written = _ingested(request)
    elif path == "worker_put":
        stored, written = _uploaded(request)
    else:
        stored, written = _direct(monkeypatch, path)
    assert written["content_sha256"] == stored["content_sha256"] != ""
    assert written["content"] != stored["content"]
    assert written["revision"] == stored["revision"] + 1


def test_the_source_worker_upload_at_an_equal_source_revision_is_the_one_skip(
    world: worker_case._World,  # noqa: F811 — the fixture
    library: worker_case._Library,  # noqa: F811 — the fixture
) -> None:
    """A source worker's upload names the upstream's own revision of the document. At
    the revision the stored copy names, a text that collapses to the stored hash is
    answered `unchanged` and nothing is stored: the upstream says it did not change.
    This is the only text write that skips on the hash, and only beside that revision."""
    world.assign()
    claim = worker_case._claim().claim
    uploaded = worker_case._put(claim)
    assert uploaded.status == "stored"
    writes, stored = library.writes, dict(library.docs[uploaded.source_uri])
    respaced = worker_case.TEXT.replace("\n\n", "\n\n\n")
    assert respaced != stored["content"]
    assert sha256_document_text(f"Tide tables\n{respaced}") == stored["content_sha256"]
    answer = worker_case._put(claim, worker_case._upload(text=respaced))
    assert answer.status == "unchanged"
    assert library.writes == writes and library.docs[uploaded.source_uri] == stored
