"""`knowledge.bulk_add` with `replace`: a second load at the same addresses retires the
first under both storage authorities, an entry its live document already matches is
neither embedded nor written, and without the flag the op adds as before."""

from __future__ import annotations

import asyncio
import functools
import json
from datetime import datetime
from typing import Any

import httpx
import pytest

from server.core import pg
from server.core.ch import sequential_reads_active
from server.core.errors import ValidationError
from server.core.vectors import codes_state
from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
from server.knowledge.app import writes as kh
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.embedder_tokens import CountsTokens
from tests.unit.source_claims_fake import FakeLeases, from_another_request

pytestmark = pytest.mark.overtaken_check

LINK = "https://pages.example.com/page-1"


class _Embedder(CountsTokens):
    model_name = "fake"
    dim = 4

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return [[0.0] * self.dim for _ in texts]


class _Store:
    """Documents and chunks in memory, with the stores' rules: the newest version row of
    a source is its document, live or a tombstone, a write retires a source's older
    chunk versions only when asked, and under the Postgres authority a write over a
    version that is no longer the head is refused. A delete made on another replica
    reaches a read of the documents only when that read is sequentially consistent or
    an own write's (`own_write` of `documents.get_many_by_uris`).
    Source claims are taken in memory (`claims`) and exclude no other writer, as an
    older build's write takes none."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, postgres: bool = False) -> None:
        self.postgres = postgres
        self.documents: dict[str, documents_repo.DocumentRow] = {}
        # A source's row on the replica that has not received its delete.
        self.behind: dict[str, documents_repo.DocumentRow] = {}
        self.chunks: list[dict[str, Any]] = []
        self.retired: set[tuple[str, int]] = set()
        self.own_retirements: list[tuple[str, int]] = []  # what a load retired of its own
        self.document_inserts = 0
        self.retirement_fails = False
        self.embedder = _Embedder()

        async def no_width_check(table: str, dim: int) -> None:
            return None

        monkeypatch.setattr(pg, "enabled", lambda: postgres)
        monkeypatch.setattr(kh, "get_embedder", lambda: self.embedder)
        monkeypatch.setattr(codes_state, "refuse_width", no_width_check)
        self.claims = FakeLeases.install(monkeypatch, heads=False)
        monkeypatch.setattr(documents_repo, "get_many_by_uris", self.get_many_by_uris)
        monkeypatch.setattr(documents_repo, "document_heads", self.document_heads)
        monkeypatch.setattr(documents_repo, "insert_many", self.insert_many)
        monkeypatch.setattr(documents_repo, "live_versions", self.document_versions)
        monkeypatch.setattr(knowledge_repo, "insert_chunks", self.insert_chunks)
        monkeypatch.setattr(knowledge_repo, "live_versions_by_uri", self.live_versions_by_uri)
        monkeypatch.setattr(knowledge_repo, "retire_versions", self.retire_versions)

    async def get_many_by_uris(
        self,
        org: str,
        namespace: str,
        uris: list[str],
        *,
        include_superseded: bool = False,
        own_write: bool = False,
    ) -> list[documents_repo.DocumentRow]:
        current = own_write or sequential_reads_active()
        rows = self.documents if current else {**self.documents, **self.behind}
        found = [rows[u] for u in uris if u in rows]
        return [d for d in found if include_superseded or d.superseded_at is None]

    async def document_heads(
        self,
        org: str,
        namespace: str,
        uris: list[str],
        *,
        deleted: bool = False,
        own_write: bool = False,
    ) -> dict[str, documents_repo.DocumentHead]:
        found = await _Store.get_many_by_uris(
            self, org, namespace, uris, include_superseded=deleted, own_write=own_write
        )
        return {
            d.source_uri: documents_repo.DocumentHead(
                d.version, d.content_sha256, d.user_id, d.revision, d.superseded_at is not None
            )
            for d in found
        }

    async def insert_many(
        self,
        rows: list[Any],
        *,
        admission: Any,
        over: Any,
        retire_older: Any = frozenset(),
        built_from: Any = (),
        chunked: bool = False,
    ) -> int:
        self.document_inserts += len(rows)
        for row in rows:
            uri = row["source_uri"]
            held = self.documents.get(uri)
            if self.postgres and over.get(uri, 0) != (held.version if held else 0):
                raise HeadMoved(uri)
            if held is None or held.version < row["version"]:
                self.documents[uri] = documents_repo.DocumentRow(**row)
            elif uri in self.behind:  # the replica this write reached lacks the newer row
                self.behind[uri] = documents_repo.DocumentRow(**row)
        if self.retirement_fails:
            raise documents_repo.OlderNotRetired(RuntimeError("the retirement was cut off"))
        for row in rows:
            if row["source_uri"] in retire_older:
                self.retired |= {
                    (c["source_uri"], c["doc_version"])
                    for c in self.chunks
                    if c["source_uri"] == row["source_uri"] and c["doc_version"] < row["version"]
                }
        return len(rows)

    async def document_versions(self, org: str, namespace: str, uris: list[str]) -> dict[str, int]:
        live = await self.get_many_by_uris(org, namespace, uris)
        return {d.source_uri: d.version for d in live}

    async def insert_chunks(self, rows: list[Any]) -> int:
        self.chunks.extend(rows)
        return len(rows)

    async def live_versions_by_uri(
        self, org: str, namespace: str, uris: list[str], *, embedding_model: str
    ) -> dict[str, set[int]]:
        return {u: live for u in uris if (live := self.live(u))}

    async def retire_versions(
        self, org: str, namespace: str, versions: Any, *, embedding_models: Any, when: Any
    ) -> None:
        self.own_retirements += [(u, int(v)) for u, v in versions]
        self.retired |= set(self.own_retirements)

    def delete(self, uri: str, *, past: int, elsewhere: bool = False) -> None:
        """A delete of `uri` as it lands under the ClickHouse authority: the chunk
        versions stored at that moment and older than its tombstone are retired, then
        the tombstone, newer than `past`, is the source's row. With `elsewhere` it lands
        on another replica, and the one a load writes to has not received it."""
        held = self.documents[uri]
        if elsewhere:
            self.behind[uri] = held
        version = max(held.version, past) + 1
        self.retired |= {
            (uri, c["doc_version"])
            for c in self.chunks
            if c["source_uri"] == uri and c["doc_version"] < version
        }
        tombstone = {"version": version, "superseded_at": datetime(2024, 5, 1, 10)}
        self.documents[uri] = held.model_copy(update=tombstone)

    def live(self, uri: str) -> set[int]:
        """The versions of `uri` that hold live chunks."""
        versions = {c["doc_version"] for c in self.chunks if c["source_uri"] == uri}
        return {v for v in versions if (uri, v) not in self.retired}

    def live_text(self, uri: str) -> set[str]:
        return {
            c["content"]
            for c in self.chunks
            if c["source_uri"] == uri and (uri, c["doc_version"]) not in self.retired
        }


def _entry(uri: str = "doc-a", content: str = "first text", **over: Any) -> dict[str, Any]:
    return {"source_uri": uri, "content": content, "title": "Title", "tags": ["t"], **over}


def _load(*entries: dict[str, Any], replace: bool = True) -> Any:
    body = KnowledgeBulkAddInput(org="o", namespace="n", entries=list(entries), replace=replace)
    return asyncio.run(kh.handle_knowledge_bulk_add(body))


def test_a_second_load_replaces_under_the_clickhouse_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when two versions are live after the second load: it did not retire the
    first."""
    store = _Store(monkeypatch)
    _load(_entry(), _entry("doc-b"))
    out = _load(_entry(content="second text"), _entry("doc-b", content="second text"))
    assert [w.source_uri for w in out.written] == ["doc-a", "doc-b"] and out.unchanged == []
    for uri in ("doc-a", "doc-b"):
        assert store.live(uri) == {store.documents[uri].version}
        assert store.live_text(uri) == {"second text"}


def test_a_second_load_replaces_under_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the second load leaves the first version's chunks live, or commits
    over a version other than the one it read (the store refuses that write)."""
    store = _Store(monkeypatch, postgres=True)
    _load(_entry())
    _load(_entry(content="second text"))
    assert store.live("doc-a") == {store.documents["doc-a"].version}
    assert store.live_text("doc-a") == {"second text"}


def test_an_unchanged_entry_is_not_embedded_or_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a reload embeds or writes an entry its live document already matches,
    or answers a batch of only such entries without naming each in `unchanged`."""
    store = _Store(monkeypatch)
    same = _entry("doc-b", metadata={"team": "db"}, source_link=LINK)
    _load(_entry(), same)
    store.embedder.texts.clear()
    chunks, inserts = len(store.chunks), store.document_inserts

    # A changed entry beside it is written, so the store does record a write.
    out = _load(_entry(content="second text"), same)
    assert [w.source_uri for w in out.written] == ["doc-a"] and out.unchanged == ["doc-b"]
    assert all("second text" in t for t in store.embedder.texts) and store.embedder.texts
    assert store.document_inserts == inserts + 1 and len(store.chunks) == chunks + 1

    store.embedder.texts.clear()
    out = _load(same, _entry(content="second text"))
    assert out.written == [] and out.unchanged == ["doc-b", "doc-a"]
    assert (out.embedding_model, out.embedding_dim) == ("fake", 4)
    assert store.embedder.texts == []
    assert store.document_inserts == inserts + 1 and len(store.chunks) == chunks + 1


@pytest.mark.parametrize(
    "change",
    [{"title": "Another title"}, {"description": "what it covers"}, {"tags": ["t", "u"]}],
    ids=["title", "description", "tags"],
)
def test_a_changed_title_alone_rewrites(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    """Fails when a reload skips an entry whose text is the same and whose title,
    description or tags differ: the document would keep the old ones."""
    store = _Store(monkeypatch)
    _load(_entry())
    out = _load(_entry(**change))
    assert [w.source_uri for w in out.written] == ["doc-a"] and out.unchanged == []
    stored = store.documents["doc-a"]
    assert {k: getattr(stored, k) for k in change} == change
    assert store.live("doc-a") == {stored.version}


@pytest.mark.parametrize(
    "content", ["first  text\n", "ﬁrst text"], ids=["whitespace", "compatibility-character"]
)
def test_a_change_the_content_hash_folds_rewrites(
    monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    """Fails when a reload skips an entry whose text differs only in whitespace or in a
    compatibility character, which the content hash folds: the document and its chunks
    would keep the old text."""
    store = _Store(monkeypatch)
    _load(_entry())
    out = _load(_entry(content=content))
    assert [w.source_uri for w in out.written] == ["doc-a"] and out.unchanged == []
    stored = store.documents["doc-a"]
    assert stored.content == content
    assert store.live("doc-a") == {stored.version}


@pytest.mark.parametrize(
    "change",
    [
        {"source_link": "https://pages.example.com/page-2"},
        {"source_modified_at": "2024-05-02T10:00:00+00:00"},
        {"metadata": {"team": "search"}},
    ],
    ids=["link", "date", "metadata"],
)
def test_a_changed_source_link_alone_rewrites(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    """Fails when a reload skips an entry that differs only in its source link, its
    source date or another metadata key."""
    store = _Store(monkeypatch)
    first = _entry(
        source_link=LINK, source_modified_at="2024-05-01T10:00:00+00:00", metadata={"team": "db"}
    )
    _load(first)
    assert _load(first).unchanged == ["doc-a"]
    sent = {**first, **change}
    out = _load(sent)
    assert [w.source_uri for w in out.written] == ["doc-a"] and out.unchanged == []
    assert json.loads(store.documents["doc-a"].metadata) == {
        **sent["metadata"],
        "source_link": sent["source_link"],
        "source_modified_at": sent["source_modified_at"],
    }


@pytest.mark.parametrize(
    "original",
    [
        {"blob_path": "f" * 64, "blob_erased_at": datetime(2024, 5, 1, 10)},
        {"blob_content_type": "application/pdf", "original_filename": "a.pdf"},
    ],
    ids=["erased", "content-type-without-bytes"],
)
@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded", "guarded"])
def test_an_entry_sends_no_original_to_compare(
    monkeypatch: pytest.MonkeyPatch, original: dict[str, Any], guarded: bool
) -> None:
    """Fails when a reload re-embeds an unguarded entry whose fields its live document
    holds, for the original the document keeps; a guarded entry, whose write would change
    that original, is written."""
    store = _Store(monkeypatch)
    _load(_entry())
    store.documents["doc-a"] = store.documents["doc-a"].model_copy(update=original)
    inserts = store.document_inserts
    out = _load(_entry(expected_revision=1 if guarded else None))
    assert out.unchanged == ([] if guarded else ["doc-a"])
    assert store.document_inserts == inserts + guarded


@pytest.mark.parametrize("under_the_claim", [False, True], ids=["before-the-claim", "under-it"])
def test_a_guarded_entry_reads_the_chunks_that_landed(
    monkeypatch: pytest.MonkeyPatch, under_the_claim: bool
) -> None:
    """Fails when a guarded entry decides on a chunk read a lagging replica served: one
    its document holds, on a replica the document's chunks have not reached, answers
    `conflict` rather than `unchanged`, before its source's claim or under it."""
    store = _Store(monkeypatch)
    _load(_entry())
    live_versions = store.live_versions_by_uri

    async def lagging(
        org: str, namespace: str, uris: list[str], *, embedding_model: str
    ) -> dict[str, set[int]]:
        """The newest row's chunks reach a sequentially consistent read alone."""
        live = await live_versions(org, namespace, uris, embedding_model=embedding_model)
        if sequential_reads_active():
            return live
        return {u: rest for u, v in live.items() if (rest := v - {store.documents[u].version})}

    monkeypatch.setattr(knowledge_repo, "live_versions_by_uri", lagging)
    guarded = _entry(content="second text", expected_revision=1)
    if under_the_claim:  # another load stores the same text while this one embeds
        embed_many = store.embedder.embed_many
        landed = False

        async def another_load_lands(texts: list[str]) -> list[list[float]]:
            nonlocal landed
            if not landed:
                landed = True
                same = [_entry(content="second text")]
                body = KnowledgeBulkAddInput(org="o", namespace="n", entries=same, replace=True)
                await from_another_request(kh.handle_knowledge_bulk_add(body))
            return await embed_many(texts)

        monkeypatch.setattr(store.embedder, "embed_many", another_load_lands)
    else:  # the first send, whose answer was lost
        assert _load(guarded).outcomes[0].outcome == "published"
    out = _load(guarded)
    assert [(o.outcome, o.revision, o.written) for o in out.outcomes] == [("unchanged", 2, False)]
    assert out.unchanged == ["doc-a"] and store.document_inserts == 2


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
def test_without_the_flag_every_entry_is_written_and_replaces_its_document(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a load without the flag skips an entry, names one in `unchanged`, or
    leaves the earlier version's chunks live under either authority: an entry replaces
    the document at its address, as an add does."""
    store = _Store(monkeypatch, postgres=postgres)
    _load(_entry(), replace=False)
    out = _load(_entry(), replace=False)
    assert [w.source_uri for w in out.written] == ["doc-a"] and out.unchanged == []
    assert store.document_inserts == 2
    assert store.live("doc-a") == {store.documents["doc-a"].version}


def test_a_retry_after_a_lost_answer_leaves_one_live_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a repeat of a load leaves two versions live: one whose rows landed
    and whose retirement did not is written again, and one that finished is skipped."""
    store = _Store(monkeypatch)
    _load(_entry())
    store.retirement_fails = True
    with pytest.raises(documents_repo.OlderNotRetired):
        _load(_entry(content="second text"))
    assert len(store.live("doc-a")) == 2  # the row is in, the first version still serves

    store.retirement_fails = False
    out = _load(_entry(content="second text"))
    assert [w.source_uri for w in out.written] == ["doc-a"]
    assert store.live("doc-a") == {store.documents["doc-a"].version}

    inserts = store.document_inserts
    assert _load(_entry(content="second text")).unchanged == ["doc-a"]
    assert store.document_inserts == inserts and len(store.live("doc-a")) == 1


def test_a_load_another_load_overtook_retires_its_own_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when two loads of one address leave two versions live in the order where
    the later one retires before the earlier one's chunks are in: the later one an older
    build's, which takes no claim."""
    store = _Store(monkeypatch)
    insert_chunks = store.insert_chunks
    overtaken = False

    async def overtaken_insert(rows: list[Any]) -> int:
        nonlocal overtaken
        if not overtaken:  # the first load's chunks land after a whole second load
            overtaken = True
            later = KnowledgeBulkAddInput(
                org="o", namespace="n", entries=[_entry(content="later text")], replace=True
            )
            await from_another_request(kh.handle_knowledge_bulk_add(later))
        return await insert_chunks(rows)

    monkeypatch.setattr(knowledge_repo, "insert_chunks", overtaken_insert)
    _load(_entry(content="earlier text"))
    assert store.live_text("doc-a") == {"later text"}
    assert store.live("doc-a") == {store.documents["doc-a"].version}


def test_a_metadata_edit_after_a_load_keeps_its_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a load retires its own chunks because a newer row of its document
    exists that holds no chunks of its own: a metadata edit rewrites the row alone."""
    store = _Store(monkeypatch)
    insert_many = store.insert_many

    async def edited_after(rows: list[Any], **kw: Any) -> int:
        written = await insert_many(rows, **kw)
        for row in rows:  # the edit lands between the load's row and its last read
            edit = {**row, "version": row["version"] + 1, "title": "Edited"}
            store.documents[row["source_uri"]] = documents_repo.DocumentRow(**edit)
        return written

    monkeypatch.setattr(documents_repo, "insert_many", edited_after)
    _load(_entry())
    assert store.live("doc-a") == {store.documents["doc-a"].version - 1}

    # Its chunks carry the title the edit replaced, so the next load writes it again.
    monkeypatch.setattr(documents_repo, "insert_many", insert_many)
    again = _load(_entry(title="Edited"))
    assert [w.source_uri for w in again.written] == ["doc-a"] and again.unchanged == []
    assert store.live("doc-a") == {store.documents["doc-a"].version}


def test_a_delete_that_overtakes_a_load_retires_the_loads_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a load leaves its chunks live at an address a delete took while the
    load ran: the tombstone is newer than the load's version and retired only the chunks
    stored before the load's, so search would serve a deleted document. The delete lands
    on another replica, so it also fails when the load reads the address without
    sequential consistency. The batch's other addresses keep their chunks."""
    store = _Store(monkeypatch)
    _load(_entry(), _entry("doc-b"))
    insert_chunks = store.insert_chunks

    async def deleted_before(rows: list[Any]) -> int:
        # The delete lands once the load has stamped its version, before its chunks.
        store.delete("doc-a", past=max(r["doc_version"] for r in rows), elsewhere=True)
        return await insert_chunks(rows)

    monkeypatch.setattr(knowledge_repo, "insert_chunks", deleted_before)
    out = _load(_entry(content="second text"), _entry("doc-b", content="second text"))
    assert [w.source_uri for w in out.written] == ["doc-a", "doc-b"]
    assert store.documents["doc-a"].superseded_at is not None
    assert store.live("doc-a") == set()
    assert store.live("doc-b") == {store.documents["doc-b"].version}
    assert store.live_text("doc-b") == {"second text"}


def test_a_delete_after_a_loads_row_is_the_only_retirement_of_its_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a load retires its chunks again at an address a delete took after the
    load's row: the delete retired them, and a restore removes the delete's retirement
    alone, so a second one would leave the restored document with no searchable chunk."""
    store = _Store(monkeypatch)
    insert_many = store.insert_many

    async def deleted_after(rows: list[Any], **kw: Any) -> int:
        written = await insert_many(rows, **kw)
        store.delete("doc-a", past=0)  # between the load's row and its last read
        return written

    monkeypatch.setattr(documents_repo, "insert_many", deleted_after)
    _load(_entry())
    assert store.documents["doc-a"].superseded_at is not None
    assert store.live("doc-a") == set() and store.own_retirements == []


def test_a_synced_documents_address_is_refused_with_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the flag lets a load change the `source:*` tags of a document a
    source's sync wrote, or writes any entry of the refused batch."""
    store = _Store(monkeypatch)
    _load(_entry(tags=["source:drive"]))
    synced = store.documents["doc-a"].model_copy(update={"actor": SYNC_WORKER_ACTOR})
    store.documents["doc-a"] = synced
    inserts, chunks = store.document_inserts, len(store.chunks)
    with pytest.raises(ValidationError) as refused:
        _load(_entry("doc-b"), _entry(tags=["source:other"]))
    assert refused.value.to_detail()["code"] == "SOURCE_TAGS_LOCKED"
    assert (store.document_inserts, len(store.chunks)) == (inserts, chunks)


async def test_the_python_helper_sends_replace_and_source_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the helper drops either argument, or sends one a caller did not give:
    a load without them must reach a server of any build as it does today."""
    from loom import Agent

    sent: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        sent.append(dict(json.loads(req.content)))
        return httpx.Response(200, json={"written": [], "unchanged": ["a"]})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    entries = [{"content": "alpha", "source_uri": "a"}]
    agent = Agent("acme", "support", "a", base_url="http://loom.test", api_key="k", auto_run=False)
    async with agent as a:
        out = await a.knowledge.bulk_add(entries, replace=True, source_class="imported")
        await a.knowledge.bulk_add(entries)
    assert out["unchanged"] == ["a"]
    assert (sent[0]["replace"], sent[0]["source_class"]) == (True, "imported")
    assert sent[0]["entries"] == entries
    assert "replace" not in sent[1] and "source_class" not in sent[1]


def test_an_entry_with_an_access_list_refuses_the_whole_call_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry's access list is dropped and the document written for every
    reader of the namespace, when the other entries are written, or when the refusal
    reads the store first or echoes an entry of the list."""
    store = _Store(monkeypatch)
    listed = {"emails": ["pat@example.com"], "checked_at": "2030-05-01T12:00:00+00:00"}
    with pytest.raises(ValidationError) as refused:
        _load(_entry(), _entry("doc-b", access=listed))
    detail = refused.value.to_detail()
    assert (detail["field"], detail["reason"]) == ("source", "access_needs_source")
    assert detail["message"].startswith("entries[1].access:")
    assert "pat@example.com" not in json.dumps(detail)
    assert store.documents == {} and store.chunks == []
