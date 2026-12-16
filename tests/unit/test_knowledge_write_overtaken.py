"""A document write a delete overtook: under the ClickHouse authority `knowledge.add`,
`knowledge.upsert` and `knowledge.bulk_add` retire their own chunks at an address where
they find a newer delete's row once their own row is in, and a write that raced no
delete pays one read of its addresses' versions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import writes as kh
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.test_bulk_add_replace import _Store

pytestmark = pytest.mark.overtaken_check

URI = "doc-a"


class _Writes(_Store):
    """`_Store` with the single-document seams an add and an upsert use, a log of what
    each write read and wrote, and a restore."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, postgres: bool = False) -> None:
        self.log: list[str] = []
        self.check_fails = False
        super().__init__(monkeypatch, postgres=postgres)

        async def none(*a: Any, **kw: Any) -> None:
            return None

        async def zero(*a: Any, **kw: Any) -> int:
            return 0

        monkeypatch.setattr(documents_repo, "get_one", self.get_one)
        monkeypatch.setattr(documents_repo, "insert_one", self.insert_one)
        monkeypatch.setattr(knowledge_repo, "find_doc_by_content_sha256", none)
        monkeypatch.setattr(knowledge_repo, "count_active_for_doc", zero)
        monkeypatch.setattr(knowledge_repo, "count_matching_chunk_hashes", zero)

    async def get_one(
        self,
        org: str,
        namespace: str,
        uri: str,
        *,
        include_superseded: bool = False,
        own_write: bool = False,
    ) -> documents_repo.DocumentRow | None:
        found = await documents_repo.get_many_by_uris(
            org, namespace, [uri], include_superseded=include_superseded, own_write=own_write
        )
        return found[0] if found else None

    async def insert_one(
        self,
        row: Any,
        *,
        admission: Any,
        over: int,
        retire_older: bool = False,
        built_from: str = "",
        chunked: bool = False,
    ) -> None:
        await documents_repo.insert_many(
            [row],
            admission=admission,
            over={row["source_uri"]: over},
            retire_older={row["source_uri"]} if retire_older else frozenset(),
            chunked=chunked,
        )

    async def get_many_by_uris(
        self,
        org: str,
        namespace: str,
        uris: list[str],
        *,
        include_superseded: bool = False,
        own_write: bool = False,
    ) -> list[documents_repo.DocumentRow]:
        if uris:  # the store reads nothing for no source
            self.log.append("rows read")
        return await super().get_many_by_uris(
            org, namespace, uris, include_superseded=include_superseded, own_write=own_write
        )

    async def document_versions(self, org: str, namespace: str, uris: list[str]) -> dict[str, int]:
        self.log.append("versions read")
        if self.check_fails:
            raise RuntimeError("the read was cut off")
        live = await super().get_many_by_uris(org, namespace, uris)
        return {d.source_uri: d.version for d in live}

    async def insert_many(self, rows: list[Any], **kw: Any) -> int:
        self.log.append("row written")
        return await super().insert_many(rows, **kw)

    def restore(self, uri: str) -> None:
        """A restore of `uri`: its delete's retirement of the chunks is taken back, a
        write's retirement of its own chunks stays, and the row is live again."""
        self.retired = {r for r in self.retired if r[0] != uri or r in self.own_retirements}
        held = self.documents[uri]
        live = {"version": held.version + 1, "superseded_at": None}
        self.documents[uri] = held.model_copy(update=live)

    def after_the_row(self) -> list[str]:
        """What the last write did once its document row was in."""
        last = len(self.log) - self.log[::-1].index("row written")
        return self.log[last:]


def _add(content: str) -> Any:
    body = KnowledgeAddInput(org="o", namespace="n", source_uri=URI, content=content, title="T")
    return asyncio.run(kh.handle_knowledge_add(body))


def _upsert(content: str) -> Any:
    body = KnowledgeUpsertInput(org="o", namespace="n", source_uri=URI, content=content, title="T")
    return asyncio.run(kh.handle_knowledge_upsert(body))


def _bulk_add(content: str) -> Any:
    entries = [
        {"source_uri": URI, "content": content, "title": "T"},
        {"source_uri": "doc-b", "content": content, "title": "T"},
    ]
    body = KnowledgeBulkAddInput(org="o", namespace="n", entries=entries)
    return asyncio.run(kh.handle_knowledge_bulk_add(body))


WRITES = pytest.mark.parametrize("write", [_add, _upsert, _bulk_add])


def _other_chunk() -> dict[str, Any]:
    """A live chunk of another address, as the fake store keeps one."""
    return {"source_uri": "doc-other", "doc_version": 1, "content": "another document"}


def _overtaken(monkeypatch: pytest.MonkeyPatch, write: Callable[[str], Any]) -> _Writes:
    """`write` at an address whose delete lands, on another replica, once the write has
    stamped its version and before its chunks are in."""
    store = _Writes(monkeypatch)
    write("first text")
    insert_chunks = store.insert_chunks

    async def deleted_before(rows: list[Any]) -> int:
        store.delete(URI, past=max(r["doc_version"] for r in rows), elsewhere=True)
        return await insert_chunks(rows)

    monkeypatch.setattr(knowledge_repo, "insert_chunks", deleted_before)
    write("second text")
    assert store.documents[URI].superseded_at is not None
    return store


def test_an_add_a_delete_overtook_leaves_no_live_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an add leaves its chunks live at an address a delete took while it
    ran, or reads the address without sequential consistency: the delete retired only
    the chunks stored before the add's, so search would serve a deleted document."""
    store = _overtaken(monkeypatch, _add)
    assert store.live(URI) == set() and store.live_text(URI) == set()


def test_an_upsert_a_delete_overtook_leaves_no_live_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an upsert leaves its chunks live at an address a delete took while it
    ran, or reads the address without sequential consistency."""
    store = _overtaken(monkeypatch, _upsert)
    assert store.live(URI) == set() and store.live_text(URI) == set()


def test_a_bulk_add_a_delete_overtook_leaves_no_live_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a load without `replace` leaves its chunks live at an address a delete
    took while it ran, or retires its chunks at the batch's other address."""
    store = _overtaken(monkeypatch, _bulk_add)
    assert store.live(URI) == set() and store.live_text(URI) == set()
    assert store.documents["doc-b"].version in store.live("doc-b")
    assert "second text" in store.live_text("doc-b")


@WRITES
def test_a_delete_after_the_row_is_the_only_retirement(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[str], Any]
) -> None:
    """Fails when a write retires its chunks again at an address a delete took after
    the write's row: a restore takes back the delete's retirement alone, so a second one
    would leave the restored document with no searchable chunk."""
    store = _Writes(monkeypatch)
    insert_many = store.insert_many

    async def deleted_after(rows: list[Any], **kw: Any) -> int:
        written = await insert_many(rows, **kw)
        store.delete(URI, past=0)  # between the write's row and its last read
        return written

    monkeypatch.setattr(documents_repo, "insert_many", deleted_after)
    write("first text")
    assert store.documents[URI].superseded_at is not None
    assert store.live(URI) == set() and store.own_retirements == []
    store.restore(URI)
    assert store.live_text(URI) == {"first text"}


@WRITES
def test_a_write_that_raced_no_delete_reads_versions_only(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[str], Any]
) -> None:
    """Fails when a write no delete raced reads a full document row, or more than its
    addresses' versions, once its row is in, or retires any of its chunks."""
    store = _Writes(monkeypatch)
    write("first text")
    assert store.after_the_row() == ["versions read"]
    assert store.own_retirements == []
    assert store.live_text(URI) == {"first text"}


@WRITES
def test_the_postgres_authority_path_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[str], Any]
) -> None:
    """Fails when a write under the Postgres authority reads anything once its row is
    in, or when one a delete overtook is not refused with its own chunks dropped."""
    store = _Writes(monkeypatch, postgres=True)
    write("first text")
    assert store.after_the_row() == []
    insert_chunks = store.insert_chunks

    async def deleted_before(rows: list[Any]) -> int:
        store.delete(URI, past=max(r["doc_version"] for r in rows))
        return await insert_chunks(rows)

    monkeypatch.setattr(knowledge_repo, "insert_chunks", deleted_before)
    with pytest.raises(HeadMoved):
        write("second text")
    assert store.after_the_row() == []
    assert store.live(URI) == set()


@WRITES
def test_a_failed_check_answers_older_not_retired(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[str], Any]
) -> None:
    """Fails when a write whose check could not read its addresses answers as if it
    had, or answers that an earlier version still serves: the row is in, the address
    held no earlier version, and an add retires none."""
    store = _Writes(monkeypatch)
    store.check_fails = True
    with pytest.raises(documents_repo.OlderNotRetired) as refused:
        write("first text")
    assert "the document is written" in str(refused.value)
    assert "earlier version" not in str(refused.value)
    assert store.documents[URI].superseded_at is None
    assert store.live_text(URI) == {"first text"}


def test_an_add_repeated_after_a_failed_check_leaves_one_live_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the repeat of an add whose check failed leaves the first attempt's
    chunks live beside its own: an add replaces the document at its address, as an
    upsert does, so the address serves the repeat's version alone."""
    store = _Writes(monkeypatch)
    store.check_fails = True
    with pytest.raises(documents_repo.OlderNotRetired):
        _add("first text")
    first = store.documents[URI].version
    store.check_fails = False
    _add("first text")
    assert store.live(URI) == {store.documents[URI].version} and first not in store.live(URI)
    assert store.own_retirements == []


@WRITES
def test_a_write_at_an_address_that_holds_a_document_retires_the_older_version(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[str], Any]
) -> None:
    """Fails when an add, an upsert or a load's entry leaves the earlier version's
    chunks live under the ClickHouse authority: the address would serve two documents,
    and one of them could not be read back."""
    store = _Writes(monkeypatch)
    write("first text")
    first = store.documents[URI].version
    write("second text")
    assert store.live(URI) == {store.documents[URI].version}
    assert store.live_text(URI) == {"second text"}
    # Retired by the row's publication, not as the write's own chunks.
    assert (URI, first) in store.retired and store.own_retirements == []


@WRITES
def test_a_write_at_a_new_address_retires_nothing(
    monkeypatch: pytest.MonkeyPatch, write: Callable[[str], Any]
) -> None:
    """Fails when a first write of an address retires a chunk: there is no older
    version, and another address's chunks are not this write's to retire."""
    store = _Writes(monkeypatch)
    asyncio.run(knowledge_repo.insert_chunks([_other_chunk()]))
    write("first text")
    assert store.retired == set()
    assert store.live_text(URI) == {"first text"} and store.live("doc-other") == {1}
