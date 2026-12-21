"""One namespace's tag rewrites stored together (`writes.store_edits`): every revision's
chunks copied in one statement before any row, the rows in one insert that retires the
older chunk versions, their effects once they are in, and the copies of a write that did
not land dropped unless it may still publish."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.core.pg_lease import PublicationPending
from server.knowledge.app import writes
from server.knowledge.domain.document_gate import decide
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import documents
from server.knowledge.store.documents import DocumentRow

ORG, NS = "acme", "support"
ROUTE, ACTOR = "knowledge.catalog.retag", "sync-worker"
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


def _live(uri: str) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id=uri,
        title="Deck",
        content="# Deck\n",
        content_sha256="a" * 64,
        tags=["source:decks"],
        metadata="{}",
        version=3,
        revision=2,
        ingested_at=T0,
    )


class _Store:
    """What the chunk copy, the insert, the effects and the cleanup were asked, and what
    each answers."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.copied: list[list[knowledge_repo.RevisionMove]] = []
        self.inserted: list[dict[str, Any]] = []
        self.dropped: list[list[tuple[str, int]]] = []
        self.effects: list[Any] = []
        self.lands = True
        self.insert_error: BaseException | None = None

        async def copy_revisions(org: str, ns: str, moves: Any) -> bool:
            assert (org, ns) == (ORG, NS)
            self.copied.append(list(moves))
            return self.lands

        async def insert_many(rows: Any, **kw: Any) -> int:
            assert self.copied  # the chunks go before any row
            self.inserted.append({"uris": [r["source_uri"] for r in rows], **kw})
            if self.insert_error is not None:
                raise self.insert_error
            return len(rows)

        async def drop(org: str, ns: str, own: Any, *_: Any) -> None:
            self.dropped.append(list(own))

        async def after_publish_many(ctxs: Any) -> list[Any]:
            assert self.inserted  # the effects run once the rows are in
            self.effects += ctxs
            return []

        monkeypatch.setattr(writes.chunk_writes, "copy_revisions", copy_revisions)
        monkeypatch.setattr(writes.documents_repo, "insert_many", insert_many)
        monkeypatch.setattr(writes, "_drop_own_chunks", drop)
        monkeypatch.setattr(writes.document_effects, "after_publish_many", after_publish_many)


def _edits(*lives: DocumentRow) -> tuple[list[DocumentRow], list[Any], Any]:
    rows = [
        documents.build_document_row(
            live, version=documents.version_past(live.version), tags=[*live.tags, "team:support"]
        )
        for live in lives
    ]
    pairs = [(r["source_uri"], str(r["content_sha256"])) for r in rows]
    return list(lives), rows, decide(ORG, NS, pairs, {}, {})


async def _store_edits(lives: list[DocumentRow], rows: list[Any], admission: Any) -> None:
    await writes.store_edits(lives, rows, admission, route=ROUTE, actor=ACTOR)


async def test_the_chunks_go_in_one_copy_the_rows_in_one_insert_then_their_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(monkeypatch)
    lives, rows, admission = _edits(_live("d/a"), _live("d/b"), _live("d/c"))
    await _store_edits(lives, rows, admission)
    [moves] = store.copied
    assert [(m.source_uri, m.revision, m.upto_version) for m in moves] == [
        ("d/a", 2, 3),
        ("d/b", 2, 3),
        ("d/c", 2, 3),
    ]
    assert all(m.to_version > 3 and m.tags[-1] == "team:support" for m in moves)
    [insert] = store.inserted
    assert insert["uris"] == ["d/a", "d/b", "d/c"]
    assert insert["over"] == {"d/a": 3, "d/b": 3, "d/c": 3}
    assert insert["retire_older"] == {"d/a", "d/b", "d/c"} and insert["chunked"] is True
    assert store.dropped == []
    assert [(c.source_uri, c.route, c.actor) for c in store.effects] == [
        ("d/a", ROUTE, ACTOR),
        ("d/b", ROUTE, ACTOR),
        ("d/c", ROUTE, ACTOR),
    ]
    assert [c.prior for c in store.effects] == lives
    assert [c.row.version for c in store.effects] == [r["version"] for r in rows]


async def test_chunks_that_did_not_all_land_store_no_row_and_go_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(monkeypatch)
    store.lands = False
    lives, rows, admission = _edits(_live("d/a"), _live("d/b"))
    with pytest.raises(BackendUnavailableError):
        await _store_edits(lives, rows, admission)
    assert store.inserted == [] and store.effects == []
    assert store.dropped == [[("d/a", rows[0]["version"]), ("d/b", rows[1]["version"])]]


async def test_a_failed_insert_drops_the_copies_of_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(monkeypatch)
    store.insert_error = RuntimeError("refused")
    lives, rows, admission = _edits(_live("d/a"), _live("d/b"))
    with pytest.raises(RuntimeError):
        await _store_edits(lives, rows, admission)
    assert store.dropped == [[("d/a", rows[0]["version"]), ("d/b", rows[1]["version"])]]
    assert store.effects == []


async def test_a_committed_insert_keeps_its_copies_and_leaves_its_effects_to_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(monkeypatch)
    store.insert_error = PublicationPending()
    lives, rows, admission = _edits(_live("d/a"), _live("d/b"))
    with pytest.raises(PublicationPending):
        await _store_edits(lives, rows, admission)
    assert store.dropped == [] and store.effects == []


async def test_no_row_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch)
    await _store_edits([], [], decide(ORG, NS, [], {}, {}))
    assert store.copied == [] and store.inserted == [] and store.effects == []
