"""A document delete's second look: under the ClickHouse authority `knowledge.delete`
and `knowledge.bulk_delete` read their addresses' live chunks once their rows are in,
and retire the ones a write stored after the delete's first retirement ran: a write of
an older build, which takes no source claim. A delete that raced no write pays that one
read."""

from __future__ import annotations

import asyncio
import contextvars
import itertools
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeBulkDeleteInput,
    KnowledgeDeleteInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import writes as kh
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import documents as documents_repo
from tests.unit.test_knowledge_write_overtaken import URI, _Writes

pytestmark = pytest.mark.overtaken_check

OTHER = "doc-b"


class _Deletes(_Writes):
    """`_Writes` with the seams a delete uses. A tombstone retires the chunk versions
    stored when its retirement runs, then its row lands, in that order; versions come
    from one counter, so a write that stamped first is the older one; and a chunk insert
    that landed on another replica reaches a chunk read only when that read is
    sequentially consistent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, postgres: bool = False) -> None:
        super().__init__(monkeypatch, postgres=postgres)
        self.fails = ""  # the step of the second look that fails
        self.lagging: set[tuple[str, int]] = set()  # chunk versions on another replica
        self.stamps: dict[tuple[str, int], datetime] = {}  # when a delete retired each
        self.before_tombstone: Callable[[], Awaitable[None]] | None = None
        tick = itertools.count(1)

        async def none(*a: Any, **kw: Any) -> None:
            return None

        monkeypatch.setattr(
            documents_repo, "version_past", lambda version=0: max(next(tick), version + 1)
        )
        monkeypatch.setattr(knowledge_repo, "count_active_for_doc", self.count_active_for_doc)
        monkeypatch.setattr(knowledge_repo, "count_active_by_uri", self.count_active_by_uri)
        monkeypatch.setattr(knowledge_repo, "mark_doc_superseded", self.mark_doc_superseded)
        monkeypatch.setattr(datasets_repo, "forget_published", none)

    def _retire(self, uri: str, below: int, at: datetime) -> None:
        for c in self.chunks:
            pair = (uri, c["doc_version"])
            if c["source_uri"] == uri and c["doc_version"] < below and pair not in self.retired:
                self.retired.add(pair)
                self.stamps[pair] = at

    def _counted(self, uri: str, below: int | None) -> int:
        """The live chunks of `uri` this read reaches, with `below` the older ones."""
        return sum(
            c["source_uri"] == uri
            and (uri, c["doc_version"]) not in self.retired
            and (below is None or c["doc_version"] < below)
            and (sequential_reads_active() or (uri, c["doc_version"]) not in self.lagging)
            for c in self.chunks
        )

    async def insert_many(self, rows: list[Any], **kw: Any) -> int:
        tombstones = {
            r["source_uri"]: r
            for r in rows
            if r["superseded_at"] is not None and r["source_uri"] in kw.get("retire_older", ())
        }
        for uri, row in tombstones.items():
            self._retire(uri, row["version"], row["superseded_at"])
        if tombstones and self.before_tombstone is not None:
            await self.before_tombstone()
        kw["retire_older"] = set(kw.get("retire_older", ())) - set(tombstones)
        return await super().insert_many(rows, **kw)

    async def count_active_for_doc(self, org: str, namespace: str, uri: str) -> int:
        return self._counted(uri, None)

    async def count_active_by_uri(
        self, org: str, namespace: str, uris: list[str], *, before_version: int | None = None
    ) -> dict[str, int]:
        if before_version is not None:
            self.log.append("chunk versions read")
            if self.fails == "read":
                raise RuntimeError("the read was cut off")
        counts = {u: self._counted(u, before_version) for u in uris}
        return {u: n for u, n in counts.items() if n}

    async def mark_doc_superseded(
        self, org: str, namespace: str, uri: str, *, before_version: int, when: datetime
    ) -> None:
        self.log.append("retired")
        if self.fails == "retirement":
            raise RuntimeError("the retirement was cut off")
        self._retire(uri, before_version, when)

    def restore(self, uri: str) -> None:
        """A restore of `uri`, by `knowledge.restore`'s rule: the chunk versions of the
        deleted row's revision that were retired at that row's `superseded_at` are live
        again, and so is the row."""
        held = self.documents[uri]
        back = {
            (uri, c["doc_version"])
            for c in self.chunks
            if c["source_uri"] == uri
            and json.loads(c["chunk_metadata"])["revision"] == held.revision
            and self.stamps.get((uri, c["doc_version"])) == held.superseded_at
        }
        self.retired -= back
        live = {"version": held.version + 1, "superseded_at": None}
        self.documents[uri] = held.model_copy(update=live)


async def _add(content: str) -> Any:
    body = KnowledgeAddInput(org="o", namespace="n", source_uri=URI, content=content, title="T")
    return await kh.handle_knowledge_add(body)


async def _upsert(content: str) -> Any:
    body = KnowledgeUpsertInput(org="o", namespace="n", source_uri=URI, content=content, title="T")
    return await kh.handle_knowledge_upsert(body)


async def _bulk_add(content: str, *, replace: bool = False) -> Any:
    entries = [{"source_uri": u, "content": content, "title": "T"} for u in (URI, OTHER)]
    body = KnowledgeBulkAddInput(org="o", namespace="n", entries=entries, replace=replace)
    return await kh.handle_knowledge_bulk_add(body)


async def _replace(content: str) -> Any:
    return await _bulk_add(content, replace=True)


async def _delete() -> int:
    """`knowledge.delete` of the address: how many chunks it answers it retired."""
    out = await kh.handle_knowledge_delete(
        KnowledgeDeleteInput(org="o", namespace="n", source_uri=URI)
    )
    return out.chunks_tombstoned if out.deleted else 0


async def _bulk_delete() -> int:
    """`knowledge.bulk_delete` of the address and another: the address's count."""
    out = await kh.handle_knowledge_bulk_delete(
        KnowledgeBulkDeleteInput(org="o", namespace="n", source_uris=[URI, OTHER])
    )
    return {d.source_uri: d.chunks_tombstoned for d in out.deleted}[URI]


Op = Callable[..., Awaitable[Any]]
WRITES = pytest.mark.parametrize("write", [_add, _upsert, _bulk_add, _replace])
DELETES = pytest.mark.parametrize("delete", [_delete, _bulk_delete])


async def _raced(
    monkeypatch: pytest.MonkeyPatch, store: _Deletes, write: Op, delete: Op
) -> asyncio.Task[int]:
    """The order neither side's first retirement covers, on a document already written,
    when the write is an older build's, which takes no claim: `write` stamps its version,
    `delete` retires what is stored, the write's chunks land on another replica, its row
    lands and it reads the address, and only then does the delete's row land. Answers
    the delete, finished or failed."""
    retired, wrote = asyncio.Event(), asyncio.Event()
    deleting: list[asyncio.Task[int]] = []
    insert_chunks = store.insert_chunks

    async def hold_the_tombstone() -> None:
        retired.set()
        await wrote.wait()

    async def after_the_retirement(rows: list[Any]) -> int:
        if not deleting:  # the write's version is stamped; the delete is another request
            deleting.append(asyncio.create_task(delete(), context=contextvars.Context()))
        await asyncio.wait_for(retired.wait(), 5)
        store.lagging |= {(r["source_uri"], r["doc_version"]) for r in rows}
        return await insert_chunks(rows)

    store.before_tombstone = hold_the_tombstone
    monkeypatch.setattr(knowledge_repo, "insert_chunks", after_the_retirement)
    await write("second text")
    monkeypatch.setattr(knowledge_repo, "insert_chunks", insert_chunks)
    store.before_tombstone = None
    wrote.set()
    await asyncio.wait(deleting)
    return deleting[0]


@WRITES
@DELETES
def test_a_delete_retires_the_chunks_a_racing_write_stored_after_its_first_retirement(
    monkeypatch: pytest.MonkeyPatch, write: Op, delete: Op
) -> None:
    """Fails when a delete leaves live the chunks a write stored between the delete's
    retirement and its row, or looks for them without sequential consistency: the write
    read the address before the delete's row and retired nothing, so search would serve
    a deleted document."""
    store = _Deletes(monkeypatch)

    async def run() -> int:
        await write("first text")
        return (await _raced(monkeypatch, store, write, delete)).result()

    tombstoned = asyncio.run(run())
    assert store.own_retirements == []  # the write found no delete: the order held
    assert store.documents[URI].superseded_at is not None
    assert store.live(URI) == set() and store.live_text(URI) == set()
    assert tombstoned == 2  # the first version's chunk and the racing write's


@DELETES
def test_a_delete_that_raced_no_write_reads_versions_only_and_retires_nothing(
    monkeypatch: pytest.MonkeyPatch, delete: Op
) -> None:
    """Fails when a delete no write raced reads more than its addresses' live chunk
    versions once its row is in, takes a second claim, or retires a second time."""
    store = _Deletes(monkeypatch)

    async def run() -> int:
        await _bulk_add("first text")
        claims = len(store.claims.takes)
        deleted = await delete()
        assert len(store.claims.takes) == claims + 1
        return deleted

    assert asyncio.run(run()) == 1
    assert store.after_the_row() == ["chunk versions read"]
    assert "retired" not in store.log
    assert store.live(URI) == set()


@DELETES
def test_a_version_stamped_after_the_delete_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, delete: Op
) -> None:
    """Fails when the second look retires chunks newer than the delete's row: they are
    a later write's, still to commit, and that write's document would have no chunk."""
    store = _Deletes(monkeypatch)
    newer: list[int] = []

    async def run() -> int:
        await _upsert("first text")
        deleting = await _raced(monkeypatch, store, _upsert, delete)
        return deleting.result()

    async def a_later_write_stores_its_chunks(rows: list[Any], **kw: Any) -> int:
        written = await insert_many(rows, **kw)
        if rows[0]["superseded_at"] is not None and not newer:
            newer.append(documents_repo.version_past())
            await store.insert_chunks(
                [{"source_uri": URI, "doc_version": newer[0], "content": "third text"}]
            )
        return written

    insert_many = store.insert_many
    monkeypatch.setattr(documents_repo, "insert_many", a_later_write_stores_its_chunks)
    assert asyncio.run(run()) == 2
    assert newer[0] > store.documents[URI].version
    assert store.live(URI) == {newer[0]} and store.live_text(URI) == {"third text"}


def _a_tied_write(monkeypatch: pytest.MonkeyPatch, store: _Deletes) -> list[int]:
    """A write that stamped the version the delete's row takes stores its chunks as that
    row lands. Answers the list that version is put in."""
    tied: list[int] = []
    insert_many = store.insert_many

    async def a_tied_write_stores_its_chunks(rows: list[Any], **kw: Any) -> int:
        written = await insert_many(rows, **kw)
        own = [r for r in rows if r["source_uri"] == URI and r["superseded_at"] is not None]
        if own and not tied:
            tied.append(own[0]["version"])
            await store.insert_chunks(
                [{"source_uri": URI, "doc_version": tied[0], "content": "tied text"}]
            )
        return written

    monkeypatch.setattr(documents_repo, "insert_many", a_tied_write_stores_its_chunks)
    return tied


@DELETES
def test_a_version_tied_with_the_delete_is_left_to_its_write(
    monkeypatch: pytest.MonkeyPatch, delete: Op
) -> None:
    """Fails when the second look retires chunks at the tombstone's own version, or
    stops retiring the older ones a racing write stored: a write that stamped the same
    version as the delete is not the delete's to retire, and when its row lands after
    the delete's its document would have no chunk."""
    store = _Deletes(monkeypatch)
    tied = _a_tied_write(monkeypatch, store)

    async def run() -> int:
        await _upsert("first text")
        deleting = await _raced(monkeypatch, store, _upsert, delete)
        return deleting.result()

    assert asyncio.run(run()) == 2  # the first version's chunk and the racing write's
    assert tied == [store.documents[URI].version]
    assert store.live(URI) == {tied[0]} and store.live_text(URI) == {"tied text"}


def test_a_delete_that_raced_a_tied_version_alone_retires_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the second look of `knowledge.delete` counts chunks at the tombstone's
    own version: the delete would retire again for a write it leaves alone. A bulk
    delete's one read is bounded by its newest tombstone, so it may read the address of
    an older one again, and retires nothing there."""
    store = _Deletes(monkeypatch)
    tied = _a_tied_write(monkeypatch, store)

    async def run() -> int:
        await _upsert("first text")
        return await _delete()

    assert asyncio.run(run()) == 1
    assert store.after_the_row() == ["chunk versions read"]
    assert "retired" not in store.log
    assert store.live(URI) == {tied[0]} and store.live_text(URI) == {"tied text"}


@DELETES
def test_restore_brings_back_the_deleted_version(
    monkeypatch: pytest.MonkeyPatch, delete: Op
) -> None:
    """Fails when the second look's retirement is not stamped at the delete, or when a
    restore of the deleted document brings back the racing write's chunks: that write's
    row never served, and its chunks record the revision after the one restored."""
    store = _Deletes(monkeypatch)

    async def run() -> None:
        await _upsert("first text")
        (await _raced(monkeypatch, store, _upsert, delete)).result()

    asyncio.run(run())
    deleted = store.documents[URI]
    assert set(store.stamps.values()) == {deleted.superseded_at}
    store.restore(URI)
    assert store.documents[URI].content == "first text"
    assert store.live_text(URI) == {"first text"}


@DELETES
def test_the_postgres_authority_path_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, delete: Op
) -> None:
    """Fails when a delete under the Postgres authority reads anything once its row is
    in: the write it raced is refused there and drops its own chunks."""
    store = _Deletes(monkeypatch, postgres=True)

    async def run() -> int:
        await _bulk_add("first text")
        return await delete()

    assert asyncio.run(run()) == 1
    assert store.after_the_row() == []
    assert store.live(URI) == set()


@DELETES
@pytest.mark.parametrize("step", ["read", "retirement"])
def test_a_failed_second_look_is_not_a_silent_pass(
    monkeypatch: pytest.MonkeyPatch, delete: Op, step: str
) -> None:
    """Fails when a delete whose second look could not read the chunks or retire what it
    found answers as if the address held no live chunk, or when its repeat leaves the
    racing write's chunks live."""
    store = _Deletes(monkeypatch)
    store.fails = step

    async def run() -> int:
        await _upsert("first text")
        deleting = await _raced(monkeypatch, store, _upsert, delete)
        refused = deleting.exception()
        assert isinstance(refused, RuntimeError)
        assert store.documents[URI].superseded_at is not None
        assert store.live_text(URI) == {"second text"}
        store.fails = ""
        return await delete()

    assert asyncio.run(run()) == 1  # the repeat counts what it retired
    assert store.live(URI) == set()
