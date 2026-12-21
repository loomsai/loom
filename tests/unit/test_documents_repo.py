"""Unit tests for server/knowledge/store/documents.py — mocked CH client."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.domain.document_gate import NO_NEW_TEXT
from server.knowledge.store.documents import (
    DocumentRow,
    get_many_by_uris,
    get_one,
    insert_many,
    insert_one,
)
from tests.unit.document_admission import admitting


class StubCH:
    def __init__(self) -> None:
        self.query_one_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_one_returns: list[dict[str, Any] | None] = []
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []
        self.insert_calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def query_one(self, sql, params=None):
        self.query_one_calls.append((sql, params or {}))
        return self.query_one_returns.pop(0) if self.query_one_returns else None

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []

    async def insert(self, table, rows, settings=None):
        self.insert_calls.append((table, rows, settings or {}))


def _doc_row() -> dict[str, Any]:
    return {
        "org": "clickhouse",
        "namespace": "ns",
        "source_uri": "kb://policy.md",
        "doc_id": "11111111-2222-3333-4444-555555555555",
        "title": "Policy",
        "content": "...",
        "tags": ["policy"],
        "metadata": '{"k":"v"}',
        "version": 1,
        "superseded_at": None,
        "ingested_at": datetime(2026, 5, 1, tzinfo=UTC),
        "content_sha256": "c" * 64,
    }


@pytest.mark.asyncio
async def test_get_one_filters_superseded_by_default() -> None:
    ch = StubCH()
    ch.query_all_returns.append([_doc_row()])
    out = await get_one("clickhouse", "ns", "kb://policy.md", ch=ch)
    sql, params = ch.query_all_calls[0]
    assert "superseded_at IS NULL" in sql
    assert "FROM loom.documents FINAL" in sql
    assert params["uris"] == ["kb://policy.md"]
    assert isinstance(out, DocumentRow)
    assert out.source_uri == "kb://policy.md"


@pytest.mark.asyncio
async def test_get_one_includes_superseded_when_requested() -> None:
    """audit/replay paths fetch the latest row regardless of supersede state."""
    ch = StubCH()
    await get_one(
        "clickhouse",
        "ns",
        "kb://policy.md",
        include_superseded=True,
        ch=ch,
    )
    sql, _ = ch.query_all_calls[0]
    assert "superseded_at IS NULL" not in sql


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("head_version", "ch_version", "served"),
    # A tie: ClickHouse's copy, which only a stamp made in place (an older build's
    # erasure tombstone) sets apart.
    [
        (5, 3, "head"),
        (3, 5, "clickhouse"),
        (5, 5, "clickhouse"),
        (None, 4, "clickhouse"),
        (4, None, "head"),
    ],
)
async def test_under_postgres_the_newer_of_the_head_and_clickhouse_answers(
    monkeypatch: pytest.MonkeyPatch,
    head_version: int | None,
    ch_version: int | None,
    served: str,
) -> None:
    """The head serves a commit ClickHouse does not have yet; ClickHouse a row a build
    that commits no heads wrote after the head."""
    from server.core import pg
    from server.knowledge.store import pg_documents

    async def _heads(
        org: str, namespace: str, uris: list[str], *, columns: tuple[str, ...]
    ) -> dict[str, Any]:
        if head_version is None:
            return {}
        row = {**_doc_row(), "version": head_version, "title": "head"}
        # The head serves above ClickHouse only while it is owed (not yet published).
        return {"kb://policy.md": pg_documents.Head(row, owed=served == "head")}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", _heads)
    ch = StubCH()
    if ch_version is not None:
        ch.query_all_returns.append([{**_doc_row(), "version": ch_version, "title": "clickhouse"}])
    out = await get_one("clickhouse", "ns", "kb://policy.md", ch=ch)
    assert out is not None and out.title == served
    sql, _ = ch.query_all_calls[0]
    assert "superseded_at IS NULL" not in sql  # a newer deleted row outranks a live one


class _LaggingRows(StubCH):
    """A replica that lags: `behind` answers a read without sequential consistency and
    `current` one with it, each filtered to the columns the statement selects.
    `sequential` holds, per statement, whether it read with sequential consistency."""

    def __init__(self, behind: dict[str, Any], current: dict[str, Any]) -> None:
        super().__init__()
        self.behind, self.current = behind, current
        self.sequential: list[bool] = []

    async def query_all(self, sql, params=None):
        from server.core import ch as ch_module

        self.sequential.append(ch_module.sequential_reads_active())
        row = self.current if self.sequential[-1] else self.behind
        narrow = "protected_at" in sql and "content" not in sql
        keep = ("source_uri", "version", "protected_by", "protected_at")
        return [{c: row[c] for c in keep} if narrow else row]


@pytest.mark.asyncio
@pytest.mark.review_rules  # the store's own read of a protection, not the stand-in
@pytest.mark.parametrize(("ch_version", "reads"), [(5, [False]), (6, [False, True])])
async def test_under_postgres_an_own_write_read_answers_no_name_an_erasure_replaced(
    monkeypatch: pytest.MonkeyPatch, ch_version: int, reads: list[bool]
) -> None:
    """Fails when an own-write read answers a name a user erasure replaced, as a replica
    read without sequential consistency still holds it: a write would store the name
    again under its claim. At the head's version (the first case) the head, which the
    erasure rewrites before ClickHouse, answers for a person column it holds as
    `<erased>`, in one statement; every other column is ClickHouse's, a name the head
    still holds too. A row newer than its head (the second case) is read again with
    sequential consistency and answers as that read holds it. A read that is no own
    write sends the one statement in both cases."""
    from server.core import pg
    from server.erasure.domain.scopes import ERASED
    from server.knowledge.store import documents, pg_documents

    ana, bo, uri = "human:ana@example.com", "human:bo@example.com", "kb://policy.md"
    behind = {
        **_doc_row(),
        "version": ch_version,
        "title": "clickhouse",
        "published_by": ana,
        "protected_by": ana,
        "protected_at": datetime(2026, 5, 1, tzinfo=UTC),
        "hidden_visible_by": bo,
    }
    rewritten = {"published_by": ERASED, "protected_by": ERASED}
    head = {**behind, "version": 5, "title": "head", **rewritten}

    async def _heads(
        org: str, namespace: str, uris: list[str], *, columns: tuple[str, ...]
    ) -> dict[str, Any]:
        row = {c: head[c] for c in columns} if columns else head
        return {uri: pg_documents.Head(row, owed=False)}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", _heads)
    ch = _LaggingRows(behind, {**behind, **rewritten})
    out = await get_one("clickhouse", "ns", uri, own_write=True, ch=ch)
    assert out is not None and ch.sequential == reads
    assert (out.title, out.published_by, out.protected_by, out.hidden_visible_by) == (
        "clickhouse",
        ERASED,
        ERASED,
        bo,
    )
    # A read of the protection alone answers the same name, in as many statements.
    ch = _LaggingRows(behind, {**behind, **rewritten})
    assert (await documents.protections("clickhouse", "ns", [uri], ch=ch))[uri] == (
        ERASED,
        behind["protected_at"],
    )
    assert ch.sequential == reads
    ch = _LaggingRows(behind, {**behind, **rewritten})
    assert await get_one("clickhouse", "ns", uri, ch=ch) is not None
    assert ch.sequential == [False]


@pytest.mark.asyncio
async def test_under_postgres_an_own_write_read_reads_a_deleted_source_with_no_head_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an own-write read answers a deleted source that has no head as a
    replica read without sequential consistency holds it: a restore writes that row
    back, with a name a user erasure replaced since. Fails too when a read that is no
    own write sends a second statement for it."""
    from server.core import pg
    from server.erasure.domain.scopes import ERASED
    from server.knowledge.store import pg_documents

    async def _heads(
        org: str, namespace: str, uris: list[str], *, columns: tuple[str, ...]
    ) -> dict[str, Any]:
        return {}

    ana, uri = "human:ana@example.com", "kb://policy.md"
    behind = {
        **_doc_row(),
        "superseded_at": datetime(2026, 5, 2, tzinfo=UTC),
        "protected_by": ana,
        "hidden_visible_by": ana,
    }
    current = {**behind, "protected_by": ERASED, "hidden_visible_by": ERASED}
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", _heads)
    ch = _LaggingRows(behind, current)
    out = await get_one("clickhouse", "ns", uri, include_superseded=True, own_write=True, ch=ch)
    assert out is not None and out.superseded_at is not None
    assert (out.protected_by, out.hidden_visible_by) == (ERASED, ERASED)
    assert ch.sequential == [False, True]
    ch = _LaggingRows(behind, current)
    out = await get_one("clickhouse", "ns", uri, include_superseded=True, ch=ch)
    assert out is not None and out.protected_by == ana and ch.sequential == [False]


@pytest.mark.asyncio
async def test_under_postgres_a_newer_deleted_row_hides_the_live_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg
    from server.knowledge.store import pg_documents

    async def _heads(
        org: str, namespace: str, uris: list[str], *, columns: tuple[str, ...]
    ) -> dict[str, Any]:
        return {"kb://policy.md": pg_documents.Head({**_doc_row(), "version": 3}, owed=False)}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", _heads)
    ch = StubCH()
    gone = {**_doc_row(), "version": 4, "superseded_at": datetime(2026, 5, 2, tzinfo=UTC)}
    ch.query_all_returns.append([gone])
    assert await get_one("clickhouse", "ns", "kb://policy.md", ch=ch) is None
    ch.query_all_returns.append([gone])
    out = await get_one("clickhouse", "ns", "kb://policy.md", include_superseded=True, ch=ch)
    assert out is not None and out.version == 4


@pytest.mark.asyncio
async def test_get_many_by_uris_emits_array_filter() -> None:
    ch = StubCH()
    ch.query_all_returns.append(
        [{**_doc_row(), "source_uri": "kb://a.md"}, {**_doc_row(), "source_uri": "kb://b.md"}]
    )
    rows = await get_many_by_uris(
        "clickhouse",
        "ns",
        ["kb://a.md", "kb://b.md"],
        ch=ch,
    )
    sql, params = ch.query_all_calls[0]
    assert "source_uri IN {uris:Array(String)}" in sql
    assert params["uris"] == ["kb://a.md", "kb://b.md"]
    assert len(rows) == 2 and all(isinstance(r, DocumentRow) for r in rows)


@pytest.mark.asyncio
async def test_get_many_by_uris_empty_input_skips_ch() -> None:
    ch = StubCH()
    out = await get_many_by_uris("clickhouse", "ns", [], ch=ch)
    assert out == []
    assert ch.query_all_calls == []


@pytest.mark.parametrize("uses_postgres", [False, True])
async def test_ordinary_sources_read_only_metadata_and_respect_the_current_revision(
    monkeypatch: pytest.MonkeyPatch, uses_postgres: bool
) -> None:
    from server.core import pg
    from server.knowledge.store.documents import ordinary_live_source_uris

    rows = [
        {"source_uri": "plain", "version": 1, "tags": []},
        {"source_uri": "mirror", "version": 1, "tags": ["source-id:connector"]},
        {"source_uri": "erased", "version": 1, "blob_erased_at": "2026-05-01T00:00:00"},
        {"source_uri": "changed", "version": 1, "tags": []},
    ]
    monkeypatch.setattr(pg, "enabled", lambda: uses_postgres)

    async def fetch(sql, org, namespace, uris, columns):
        assert "jsonb_object_agg" in sql
        assert set(columns) == {
            "source_uri",
            "version",
            "superseded_at",
            "access_json",
            "tags",
            "blob_erased_at",
        }
        return [
            {
                "source_uri": "changed",
                "row": {"source_uri": "changed", "version": 2, "access_json": "{}"},
                "owed": True,
            }
        ]

    monkeypatch.setattr(pg, "fetch", fetch)
    ch = StubCH()
    ch.query_all_returns.append(rows)
    uris = [row["source_uri"] for row in rows]
    expected = {"plain"} if uses_postgres else {"plain", "changed"}
    assert await ordinary_live_source_uris("clickhouse", "ns", uris, ch=ch) == expected
    sql, _ = ch.query_all_calls[0]
    assert "content" not in sql and "FINAL" in sql


@pytest.mark.asyncio
async def test_insert_one_forces_synchronous_visibility() -> None:
    ch = StubCH()
    row = _doc_row()
    await insert_one(row, admission=admitting(row), over=0, ch=ch)
    table, rows, settings = ch.insert_calls[0]
    assert table == "loom.documents"
    assert len(rows) == 1
    # search-visibility contract: next FINAL read sees this row
    assert settings.get("async_insert") == 0


@pytest.mark.asyncio
async def test_insert_many_returns_count_and_skips_on_empty() -> None:
    ch = StubCH()
    rows = [_doc_row(), _doc_row(), _doc_row()]
    n = await insert_many(rows, admission=admitting(*rows), over={}, ch=ch)
    assert n == 3
    n2 = await insert_many([], admission=NO_NEW_TEXT, over={}, ch=ch)
    assert n2 == 0
    # Only one CH insert call (the empty one short-circuited)
    assert len(ch.insert_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("owed", [True, False])
async def test_under_postgres_a_head_clickhouse_lost_serves_only_while_owed(
    monkeypatch: pytest.MonkeyPatch, owed: bool
) -> None:
    """ClickHouse holds no row of the source: a head still owed to it is a commit not yet
    published and serves; one owing nothing was erased by a build that keeps no heads,
    and is dropped."""
    from server.core import pg
    from server.knowledge.store import pg_documents

    dropped: list[tuple[str, int]] = []

    async def _heads(
        org: str, namespace: str, uris: list[str], *, columns: tuple[str, ...]
    ) -> dict[str, Any]:
        return {"kb://policy.md": pg_documents.Head({**_doc_row(), "version": 3}, owed=owed)}

    async def _drop(org: str, namespace: str, uri: str, version: int) -> None:
        dropped.append((uri, version))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", _heads)
    monkeypatch.setattr(pg_documents, "drop_unbacked", _drop)
    out = await get_one("clickhouse", "ns", "kb://policy.md", ch=StubCH())
    assert (out is not None) is owed
    assert dropped == ([] if owed else [("kb://policy.md", 3)])


@pytest.mark.asyncio
async def test_under_postgres_a_replica_behind_the_head_never_drops_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replica read misses a row just published: the sequentially consistent read
    finds it, so the head serves and stays."""
    from server.core import ch as ch_module
    from server.core import pg
    from server.knowledge.store import pg_documents

    dropped: list[str] = []
    sequential: list[bool] = []

    async def _heads(
        org: str, namespace: str, uris: list[str], *, columns: tuple[str, ...]
    ) -> dict[str, Any]:
        return {"kb://policy.md": pg_documents.Head({**_doc_row(), "version": 3}, owed=False)}

    async def _drop(org: str, namespace: str, uri: str, version: int) -> None:
        dropped.append(uri)

    class _LaggingCH(StubCH):
        async def query_all(self, sql, params=None):
            sequential.append(ch_module.sequential_reads_active())
            return [{**_doc_row(), "version": 3}] if sequential[-1] else []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", _heads)
    monkeypatch.setattr(pg_documents, "drop_unbacked", _drop)
    out = await get_one("clickhouse", "ns", "kb://policy.md", ch=_LaggingCH())
    assert out is not None and out.version == 3
    assert sequential == [False, True] and dropped == []


@pytest.mark.asyncio
async def test_under_postgres_a_jobs_commit_not_yet_published_counts_as_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ingest run that stopped after its commit: the head (or the delivery still owed)
    names the job, so the next run finishes it instead of retiring its chunks."""
    from server.core import pg
    from server.knowledge.store import documents, pg_documents

    async def _committed(org: str, namespace: str, uri: str, ingestion_id: str) -> int | None:
        return 4 if ingestion_id == "job-1" else None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "committed_revision", _committed)
    ch = StubCH()
    assert await documents.revision_by_ingestion("o", "n", "u", "job-1", ch=ch) == 4
    assert ch.query_one_calls == []
    assert await documents.revision_by_ingestion("o", "n", "u", "job-2", ch=ch) is None
    assert len(ch.query_one_calls) == 1  # ClickHouse, for a row published before heads


@pytest.mark.asyncio
async def test_under_postgres_a_published_head_an_older_build_purged_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older build's user purge deleted the head's version and left another writer's
    older row, stamped deleted: confirmed where every write is, the head is dropped and
    the document reads as deleted."""
    from server.core import pg
    from server.knowledge.store import pg_documents

    dropped: list[int] = []
    older = {**_doc_row(), "version": 1, "superseded_at": datetime(2026, 5, 2, tzinfo=UTC)}

    async def _heads(
        org: str, namespace: str, uris: list[str], *, columns: tuple[str, ...]
    ) -> dict[str, Any]:
        return {"kb://policy.md": pg_documents.Head({**_doc_row(), "version": 3}, owed=False)}

    async def _drop(org: str, namespace: str, uri: str, version: int) -> None:
        dropped.append(version)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", _heads)
    monkeypatch.setattr(pg_documents, "drop_unbacked", _drop)
    ch = StubCH()
    ch.query_all_returns += [[older], [older]]
    assert await get_one("clickhouse", "ns", "kb://policy.md", ch=ch) is None
    assert dropped == [3]
    ch.query_all_returns += [[older], [older]]
    out = await get_one("clickhouse", "ns", "kb://policy.md", include_superseded=True, ch=ch)
    assert out is not None and out.version == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["get_many_by_uris", "revision_heads", "document_heads"])
async def test_under_postgres_an_own_write_read_rereads_the_sources_with_no_head(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Read without sequential consistency, a live source with no head may be a row
    since erased or taken back: with `own_write` it is read again with sequential
    consistency, in the statement that confirms a published head ClickHouse lacks. A
    read of rows reads a deleted source with no head again too, since a write stores
    what it holds; a read of heads alone does not. A head-backed source at its head's
    version is not read again. The first read is without sequential consistency inside
    a caller's sequential scope too."""
    from server.core import ch as ch_module
    from server.core import pg
    from server.knowledge.store import documents, pg_documents

    deleted = datetime(2026, 5, 2, tzinfo=UTC)
    rows = {
        "a": {**_doc_row(), "source_uri": "a", "version": 2},
        "b": {**_doc_row(), "source_uri": "b", "version": 2},
        "c": {**_doc_row(), "source_uri": "c", "version": 2, "superseded_at": deleted},
    }

    async def _heads(
        org: str, namespace: str, uris: list[str], *, columns: tuple[str, ...]
    ) -> dict[str, Any]:
        return {
            "a": pg_documents.Head(rows["a"], owed=False),
            "d": pg_documents.Head({**_doc_row(), "source_uri": "d", "version": 3}, owed=False),
        }

    async def _head_revisions(
        org: str, namespace: str, held: dict[str, int]
    ) -> dict[str, pg_documents.HeadRevision]:
        return {"a": pg_documents.HeadRevision(2, 1, False, 0)}

    async def _head_hashes(
        org: str, namespace: str, held: dict[str, int]
    ) -> dict[str, pg_documents.HeadHash]:
        return {"a": pg_documents.HeadHash(2, False, "", "-", 1)}

    class _CH(StubCH):
        async def query_all(self, sql, params=None):
            sequential = ch_module.sequential_reads_active()
            self.query_all_calls.append((sql, {**(params or {}), "sequential": sequential}))
            return [
                {
                    **row,
                    "user_id": "-",
                    "revision": 1,
                    "text_bytes": 3,
                    "deleted": row["superseded_at"] is not None,
                }
                for uri, row in rows.items()
                if uri in params["uris"]
            ]

    async def _drop(org: str, namespace: str, uri: str, version: int) -> None:
        pass

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", _heads)
    monkeypatch.setattr(pg_documents, "head_revisions", _head_revisions)
    monkeypatch.setattr(pg_documents, "head_hashes", _head_hashes)
    monkeypatch.setattr(pg_documents, "drop_unbacked", _drop)
    reader = getattr(documents, read)
    uris = ["a", "b", "c", "d"]
    expected = [
        (uris, False),
        (["d", "b", "c"] if read == "get_many_by_uris" else ["b"], True),
    ]

    ch = _CH()
    await reader("o", "n", uris, own_write=True, ch=ch)
    assert [(p["uris"], p["sequential"]) for _, p in ch.query_all_calls] == expected

    ch = _CH()
    with ch_module.sequential_reads():  # a delete's or a restore's scope
        await reader("o", "n", uris, own_write=True, ch=ch)
    assert [(p["uris"], p["sequential"]) for _, p in ch.query_all_calls] == expected

    # Without the flag neither b nor c is read again.
    ch = _CH()
    await reader("o", "n", uris, own_write=False, ch=ch)
    reread = [p["uris"] for _, p in ch.query_all_calls[1:]]
    assert reread == ([["d"]] if read == "get_many_by_uris" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["get_many_by_uris", "revision_heads", "document_heads"])
@pytest.mark.parametrize("own_write", [False, True])
async def test_under_clickhouse_own_write_makes_the_one_statement_sequential(
    monkeypatch: pytest.MonkeyPatch, read: str, own_write: bool
) -> None:
    """Under the ClickHouse authority `own_write` runs the read's one statement with
    sequential consistency, and the scope ends with the read."""
    from server.core import ch as ch_module
    from server.core import pg
    from server.knowledge.store import documents

    class _CH(StubCH):
        async def query_all(self, sql, params=None):
            sequential = ch_module.sequential_reads_active()
            self.query_all_calls.append((sql, {**(params or {}), "sequential": sequential}))
            return []

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _CH()
    await getattr(documents, read)("o", "n", ["a", "b"], own_write=own_write, ch=ch)
    assert [p["sequential"] for _, p in ch.query_all_calls] == [own_write]
    assert not ch_module.sequential_reads_active()


@pytest.mark.asyncio
async def test_under_postgres_a_publish_whose_delivery_could_not_be_cleared_is_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row is in and Postgres fails clearing the delivery: the write is committed and
    published, so it answers PUBLICATION_PENDING (the worker clears the delivery), never
    an error after which its writer would retire its chunks."""
    from server.core import pg
    from server.core.pg import PostgresUnavailableError
    from server.core.pg_lease import PublicationPending
    from server.knowledge.store import pg_documents

    async def _commit(rows: Any, **_: Any) -> float:
        return float("inf")

    async def _clear(rows: Any, **_: Any) -> None:
        raise PostgresUnavailableError("gone")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "commit", _commit)
    monkeypatch.setattr(pg_documents, "complete_own", _clear)
    ch = StubCH()
    row = {**_doc_row(), "version": 5}
    with pytest.raises(PublicationPending):
        await insert_one(row, admission=admitting(row), over=0, ch=ch)  # type: ignore[arg-type]
    assert [t for t, _, _ in ch.insert_calls] == ["loom.documents"]


@pytest.mark.asyncio
async def test_a_commit_taken_back_waits_out_its_deliverys_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A holder of the dropped delivery may still land the row: the caller deletes it from
    ClickHouse only once that lease is waited out."""
    from server.core import pg
    from server.knowledge.store import documents, pg_documents

    waited: list[list[float]] = []

    async def _drop(org: str, namespace: str, uri: str, version: int) -> list[float]:
        return [3.0]

    async def _wait(leases: list[float]) -> None:
        waited.append(leases)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "drop_version", _drop)
    monkeypatch.setattr(pg, "wait_out", _wait)
    await documents.drop_committed("o", "n", "u", 5)
    assert waited == [[3.0]]


def test_a_head_keeps_its_datetimes_to_the_second_as_clickhouse_does() -> None:
    from server.knowledge.store import pg_documents

    stored = pg_documents.encode_row(
        {"superseded_at": datetime(2026, 5, 2, 10, 0, 0, 123456), "ingested_at": None}
    )
    assert stored["superseded_at"] == "2026-05-02T10:00:00"


def test_a_head_keeps_text_postgres_cannot_store_exactly() -> None:
    """A NUL or a lone surrogate in a document's text (which ClickHouse stores) is kept in
    the head's row in base64 and comes back as it was, so such a document can be
    deleted, edited and restored; only a key column refuses one."""
    import json

    from server.core import pg
    from server.core.errors import ValidationError
    from server.knowledge.store import pg_documents

    row = {"content": "a\x00b", "title": "\ud800x", "tags": ["t\x00", "ok"], "revision": 2}
    stored = pg_documents.encode_row(row)
    assert not pg.unstorable(stored)  # nothing left that Postgres text cannot hold
    json.dumps(stored)  # plain JSON, as the jsonb codec writes it
    assert pg_documents.decode_row(stored) == row
    with pytest.raises(ValidationError, match="source_uri"):
        pg_documents.encode_row({"source_uri": "a\x00"})


@pytest.mark.asyncio
async def test_a_tombstone_retires_its_chunks_before_its_row_and_a_version_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once a delete is visible its chunks are retired already, so a restore that reads it
    brings them back and no retirement lands after it; a new version's older chunks
    serve until its row does."""
    from server.knowledge.store import chunks as chunks_repo
    from server.knowledge.store import documents

    order: list[str] = []

    class _CH(StubCH):
        async def insert(self, table, rows, settings=None):
            order.append("row")

    clients: list[Any] = []

    async def retire(org: str, ns: str, before: dict[str, int], **kw: Any) -> None:
        order.append("retire")
        clients.append(kw.get("ch"))

    monkeypatch.setattr(chunks_repo, "mark_docs_superseded", retire)
    gone = {**_doc_row(), "version": 5, "superseded_at": datetime(2026, 5, 2, tzinfo=UTC)}
    ch = _CH()
    await documents.publish([gone], retire_older={"kb://policy.md"}, ch=ch)
    assert order == ["retire", "row"]
    order.clear()
    await documents.publish([{**_doc_row(), "version": 6}], retire_older={"kb://policy.md"}, ch=ch)
    assert order == ["row", "retire"]
    assert clients == [ch, ch]  # the retirements go through the client the rows do


@pytest.mark.asyncio
async def test_under_postgres_a_source_uri_postgres_cannot_store_is_read_from_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No head holds such a key, so the heads' read never sends it (Postgres would refuse
    the statement): the document ClickHouse holds under it reads, deletes and edits as any
    source without a head."""
    from server.core import pg

    sent: list[list[str]] = []

    async def _fetch(sql: str, *args: Any) -> list[Any]:
        sent.append(list(args[2]))
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", _fetch)
    ch = StubCH()
    ch.query_all_returns.append([{**_doc_row(), "source_uri": "kb://a\x00.md"}])
    rows = await get_many_by_uris("clickhouse", "ns", ["kb://a\x00.md", "kb://b.md"], ch=ch)
    assert [r.source_uri for r in rows] == ["kb://a\x00.md"]
    assert sent == [["kb://b.md"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["postgres", "clickhouse"])
async def test_a_write_cancelled_after_its_commit_is_marked_as_may_have_committed(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Cancelled while it publishes (after its Postgres commit, or with its row's insert
    under way): the row is committed or may land, so the cancel carries the mark that
    keeps its writer from retiring its chunks (`pg.may_have_committed`)."""
    import asyncio

    from server.core import pg
    from server.knowledge.store import pg_documents

    async def _commit(rows: Any, **_: Any) -> float:
        return float("inf")

    class _CH(StubCH):
        async def insert(self, table, rows, settings=None):
            raise asyncio.CancelledError()

    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg_documents, "commit", _commit)
    with pytest.raises(asyncio.CancelledError) as raised:
        row = {**_doc_row(), "version": 5}
        await insert_one(row, admission=admitting(row), over=0, ch=_CH())  # type: ignore[arg-type]
    assert pg.may_have_committed(raised.value)


def _address_check(monkeypatch: pytest.MonkeyPatch, ch: StubCH, *, owed: bool = False) -> list[str]:
    """Route a report page's address check to `ch` and one Postgres head; returns the
    Postgres statements it sends."""
    from server.core import pg
    from server.knowledge.app import source_access
    from server.knowledge.store import documents

    statements: list[str] = []
    head = {**_doc_row(), "source_uri": "kb://head", "version": 3}

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        statements.append(sql)
        return [{"source_uri": "kb://head", "version": 3, "row": head, "owed": owed}]

    async def execute(sql: str, *args: Any) -> None:
        raise AssertionError("an address check writes nothing")

    async def prepare(org: str, namespaces: list[str]) -> Any:
        return source_access.ReadPlan(org)

    monkeypatch.setattr(documents, "_default_client", lambda: ch)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg, "execute", execute)
    return statements


@pytest.mark.asyncio
async def test_a_report_page_checks_addresses_without_reading_document_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app.document_reads import known_documents

    gone = {
        **_doc_row(),
        "source_uri": "kb://gone",
        "superseded_at": datetime(2026, 5, 2, tzinfo=UTC),
    }
    ch = StubCH()
    ch.query_all_returns.append([gone])
    _address_check(monkeypatch, ch)
    targets = [("kb://gone", ""), ("kb://never", "")]
    known = await known_documents("clickhouse", "ns", targets, publish=False)
    assert known == {("kb://gone", "")}
    sql = ch.query_all_calls[0][0]
    assert "content" not in sql and "superseded_at IS NULL" not in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("owed", [True, False])
async def test_under_postgres_an_address_check_reads_heads_without_their_rows(
    monkeypatch: pytest.MonkeyPatch, owed: bool
) -> None:
    """A head owed to ClickHouse is a commit not yet published, so its address is known.
    One owing nothing that ClickHouse no longer holds was erased, as `knowledge.get` finds
    it, and the check leaves dropping it to a text read."""
    from server.core import pg
    from server.knowledge.app.document_reads import known_documents

    ch = StubCH()
    statements = _address_check(monkeypatch, ch, owed=owed)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    known = await known_documents("clickhouse", "ns", [("kb://head", "")], publish=False)
    assert (("kb://head", "") in known) is owed
    assert all("h.row" not in sql for sql in statements)
    assert all("content" not in sql for sql, _ in ch.query_all_calls)
