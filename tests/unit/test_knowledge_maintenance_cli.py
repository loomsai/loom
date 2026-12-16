"""loom rechunk / loom lexical-stats-rebuild: migrate existing corpora onto
section chunking and keep BM25 document frequency honest."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.core import bm25


def test_rechunk_reupserts_every_live_document_from_stored_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import ops
    from server.knowledge.store import documents as documents_repo

    pages = [
        [
            {
                "source_uri": "kb://a",
                "ingested_at": datetime(2026, 1, 2, tzinfo=UTC),
                "chunk_count": 3,
            },
            {
                "source_uri": "kb://b",
                "ingested_at": datetime(2026, 1, 1, tzinfo=UTC),
                "chunk_count": 2,
            },
        ],
    ]
    seen_cursors: list[Any] = []

    async def _list(
        org: str,
        namespaces: list[str],
        *,
        include_superseded: bool,
        cursor: Any,
        limit: int,
        **kw: Any,
    ) -> list[Any]:
        seen_cursors.append(cursor)
        return pages.pop(0) if pages else []

    async def _get_one(org: str, ns: str, uri: str, **kw: Any) -> Any:
        if uri == "kb://b":
            return None  # vanished between list and read
        return NS(
            content="# H\n\nbody",
            title="A",
            description="d",
            tags=["t"],
            metadata='{"k": 1}',
            version=7,
        )

    upserts: list[Any] = []

    async def _upsert(inp: Any, *, read_version: int | None = None, review_route: str = "") -> Any:
        assert review_route == "internal:rechunk"  # a rewrite of the stored text: never refused
        upserts.append(inp)
        assert read_version == 7  # a write since the read is refused, never undone
        return NS(chunks_created=5, chunks_superseded=3)

    monkeypatch.setattr(documents_repo, "list_with_chunk_counts", _list)
    monkeypatch.setattr(documents_repo, "get_one", _get_one)
    monkeypatch.setattr("server.knowledge.app.writes.handle_knowledge_upsert", _upsert)

    out = asyncio.run(ops.rechunk_namespace("o", "ns", page_size=100))
    assert out["documents"] == 2 and out["rechunked"] == 1
    assert out["chunks_before"] == 5 and out["chunks_after"] == 5
    assert out["failed"] == ["kb://b: no live document row"]
    assert seen_cursors == [None]  # one short page -> no second fetch
    u = upserts[0]
    assert (u.source_uri, u.content, u.title, u.description, u.tags, u.metadata) == (
        "kb://a",
        "# H\n\nbody",
        "A",
        "d",
        ["t"],
        {"k": 1},
    )

    # dry run lists without writing; source filter narrows
    pages.append(
        [
            {
                "source_uri": "kb://a",
                "ingested_at": datetime(2026, 1, 2, tzinfo=UTC),
                "chunk_count": 3,
            }
        ]
    )
    out = asyncio.run(ops.rechunk_namespace("o", "ns", dry_run=True, source_uri="kb://a"))
    assert out["dry_run"] and out["documents"] == 1 and out["rechunked"] == 0 and len(upserts) == 1


class _FakeCH:
    """Rows per aggregate table; `search_rows` is the namespace's count of search rows, of
    which the sample a rebuild reads holds one in `every`."""

    def __init__(self, counts: dict[str, int], search_rows: int = 0) -> None:
        self.counts = counts
        self.search_rows = search_rows
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        table = " ".join(sql.split()).split("FROM ")[1].split(" ")[0]
        return {"n": self.counts.get(table, 0)}

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        from server.memory.domain import spelling_rollup_sql

        assert sql == spelling_rollup_sql.SAMPLE_SQL
        assert params is not None
        key = {"agent": "a", "user_id": "-", "session_id": "-"}
        return [
            {"namespace": ns, **key, "memory_key": f"k{i:06}"}
            for ns in params["ns"]
            for i in range(self.search_rows // params["every"])
        ]

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.executed.append((" ".join(sql.split()), dict(params or {})))


def test_lexical_stats_rebuild_deletes_then_reinserts_from_live_rows_per_plane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import leases
    from server.memory.store.term_freq import rebuild

    ch = _FakeCH(
        {"loom.chunk_term_freq": 40, "loom.memory_term_freq": 0, "loom.memory_spelling_freq": 5},
        search_rows=450_000,
    )
    claims: list[tuple[str, int]] = []

    @asynccontextmanager
    async def cluster_lease(name: str, **_kw: Any) -> AsyncIterator[None]:
        claims.append((name, len(ch.executed)))
        yield
        claims.append((name, len(ch.executed)))

    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    planes = ("knowledge", "memory", "spelling")
    deleted = asyncio.run(rebuild(ch, org="o", namespace="ns", planes=planes))
    assert deleted == {"knowledge": 40, "memory": 0, "spelling": 5}
    sqls = [s for s, _ in ch.executed]
    # knowledge: delete (had rows) then insert; memory: insert only (nothing to delete)
    assert sqls[0].startswith(
        "ALTER TABLE loom.chunk_term_freq DELETE WHERE org = {org:String} AND namespace = {ns:String}"
    )
    assert "mutations_sync = 2" in sqls[0]
    assert sqls[1].startswith("INSERT INTO loom.chunk_term_freq")
    assert (
        "uniqExactState((source_uri, chunk_idx))" in sqls[1]
        and "doc_superseded_at IS NULL" in sqls[1]
    )
    assert sqls[2].startswith("INSERT INTO loom.memory_term_freq")
    assert "tombstoned_at IS NULL" in sqls[2] and "splitByNonAlpha(content_excerpt)" in sqls[2]
    # memory_embeddings is a ReplacingMergeTree: without FINAL an older live
    # version of a tombstoned row still counts toward document frequency.
    assert "FROM loom.memory_embeddings FINAL ARRAY JOIN" in sqls[2]
    # spelling: delete then insert, the roll-up's fold over the namespace's live rows, one
    # range of about 200k of its 450k rows a statement, cut at its sampled keys
    assert sqls[3].startswith(
        "ALTER TABLE loom.memory_spelling_freq DELETE WHERE org = {org:String} AND "
        "namespace = {ns:String}"
    )
    folds = ch.executed[4:]
    for sql, _ in folds:
        assert sql.startswith("INSERT INTO loom.memory_spelling_freq")
        assert "FROM loom.memory_embeddings FINAL ARRAY JOIN" in sql
        assert "status IN ('active', 'conflicted')" in sql
        assert "WHERE namespace = {ns:String} AND org = {slice_org:String}" in sql
    assert [(p["ns"], p.get("slice_after_3"), p.get("slice_upto_3")) for _, p in folds] == [
        ("ns", None, "k000194"),
        ("ns", "k000194", "k000389"),
        ("ns", "k000389", None),
    ]
    assert all(p == {"org": "o", "ns": "ns"} for _, p in ch.executed[:4])
    # only the spelling plane's delete and fold run under the namespace's claim, which a
    # user erasure's rebuild also takes
    assert claims == [("spelling.rebuild/o/ns", 3), ("spelling.rebuild/o/ns", 7)]
    # plane selection
    ch = _FakeCH({})
    asyncio.run(rebuild(ch, org="o", namespace="ns", planes=("memory",)))
    assert [s.split(" ")[2] for s, _ in ch.executed] == ["loom.memory_term_freq"]


def test_lexical_stats_rebuild_refills_the_session_statistics_and_marks_the_namespace() -> None:
    from server.memory.store.term_freq import rebuild

    ch = _FakeCH({"loom.session_term_freq": 9})
    assert asyncio.run(rebuild(ch, org="o", namespace="ns", planes=("sessions",))) == {
        "sessions": 9
    }
    delete, conversation, evidence, marker = (s for s, _ in ch.executed)
    assert delete.startswith(
        "ALTER TABLE loom.session_term_freq DELETE "
        "WHERE org = {org:String} AND namespace = {ns:String}"
    )
    # each corpus counts its live user and assistant turns of the one namespace
    assert "'conversation', term_hash" in conversation and "FROM loom.conversations" in conversation
    assert "'evidence', term_hash" in evidence and "FROM loom.memory_evidence" in evidence
    for sql in (conversation, evidence):
        assert "WHERE org = {org:String} AND namespace = {ns:String}" in sql
        assert "tombstoned_at IS NULL" in sql and "role IN ('user', 'assistant')" in sql
        assert f"length(t) >= {bm25.MIN_TERM_LEN}" in sql and "{month:UInt32}" not in sql
    assert "SELECT {org:String}, {ns:String}, 'backfilled'" in marker


def test_session_backfill_fills_each_unmarked_namespace_by_month_then_marks_all() -> None:
    from server.memory.store.term_freq import backfill_sessions

    class Backfill(_FakeCH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            sql = " ".join(sql.split())
            if "corpus = {c:String}" in sql:  # the namespaces already filled
                return [{"org": "o", "namespace": "done"}]
            if "DISTINCT org, namespace FROM loom.conversations" in sql:
                return [{"org": "o", "namespace": "a"}, {"org": "o", "namespace": "done"}]
            if "DISTINCT org, namespace FROM loom.memory_evidence" in sql:
                return [{"org": "o", "namespace": "a"}]
            if "FROM loom.conversations" in sql:
                return [{"m": 202611}, {"m": 202612}]
            return []  # no evidence months

    ch = Backfill({})
    lines: list[str] = []
    assert asyncio.run(backfill_sessions(ch, progress=lines.append)) == 2
    assert lines == ["1/2 namespaces", "2/2 namespaces"]
    *inserts, marker, everyone = ch.executed
    assert [p for _, p in inserts] == [
        {"org": "o", "ns": "a", "month": 202611},
        {"org": "o", "ns": "a", "month": 202612},
    ]
    assert all("toYYYYMM(ts) = {month:UInt32}" in s for s, _ in inserts)
    assert "ALTER" not in " ".join(s for s, _ in ch.executed)  # a rerun deletes nothing
    assert (marker[1], everyone[1]) == ({"org": "o", "ns": "a"}, {"org": "", "ns": ""})
    assert "'backfilled'" in marker[0] and "'backfilled'" in everyone[0]


def test_a_spelling_fold_cut_off_leaves_the_claim_to_expire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse runs a fold cut off on its client on to its deadline, so the claim is
    not released: no other rebuild deletes before the fold can no longer land. Each
    statement of the fold runs under that deadline."""
    from server.core import leases
    from server.core.ch import statement_timeout_var
    from server.memory.domain import spelling_rollup_sql
    from server.memory.store.term_freq import rebuild

    bounds: list[float] = []
    ends: list[str] = []

    class CutOff(_FakeCH):
        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            await super().execute(sql, params)
            if "INSERT INTO" in sql:
                bounds.append(statement_timeout_var.get())
                if len(bounds) == 2:
                    raise TimeoutError("the fold was cut off")

    @asynccontextmanager
    async def cluster_lease(name: str, **_kw: Any) -> AsyncIterator[Any]:
        claim = NS(expired=False)
        claim.let_expire = lambda: setattr(claim, "expired", True)
        try:
            yield claim
        finally:
            ends.append("expire" if claim.expired else "release")

    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    with pytest.raises(TimeoutError):
        ch = CutOff({}, search_rows=spelling_rollup_sql.SLICE_ROWS + 1)
        asyncio.run(rebuild(ch, org="o", namespace="ns", planes=("spelling",)))
    assert ends == ["expire"]
    assert bounds == [spelling_rollup_sql.FOLD_TIMEOUT_S] * 2


def test_rechunk_counts_a_committed_write_awaiting_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PUBLICATION_PENDING says the document committed: rechunked, not failed."""
    from server.cli import ops
    from server.core.pg_lease import PublicationPending
    from server.knowledge.store import documents as documents_repo

    pages = [[{"source_uri": "kb://a", "ingested_at": datetime(2026, 1, 2, tzinfo=UTC)}]]

    async def _list(org: str, namespaces: list[str], **kw: Any) -> list[Any]:
        return pages.pop(0) if pages else []

    async def _get_one(org: str, ns: str, uri: str, **kw: Any) -> Any:
        return NS(content="body", title="A", description="", tags=[], metadata="", version=1)

    async def _pending(inp: Any, **kw: Any) -> Any:
        raise PublicationPending()

    monkeypatch.setattr(documents_repo, "list_with_chunk_counts", _list)
    monkeypatch.setattr(documents_repo, "get_one", _get_one)
    monkeypatch.setattr("server.knowledge.app.writes.handle_knowledge_upsert", _pending)
    out = asyncio.run(ops.rechunk_namespace("o", "ns", page_size=100))
    assert (out["rechunked"], out["failed"]) == (1, [])


def test_rechunk_walks_the_pages_with_the_namespace_in_its_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import ops
    from server.knowledge.store import documents as documents_repo

    at = datetime(2026, 1, 2, tzinfo=UTC)
    pages = [[{"source_uri": "kb://a", "ingested_at": at}], []]
    seen: list[Any] = []

    async def _list(org: str, namespaces: list[str], *, cursor: Any, **kw: Any) -> list[Any]:
        seen.append((namespaces, cursor))
        return pages.pop(0)

    monkeypatch.setattr(documents_repo, "list_with_chunk_counts", _list)
    asyncio.run(ops.rechunk_namespace("o", "ns", page_size=1, dry_run=True))
    assert seen == [(["ns"], None), (["ns"], (at, "ns", "kb://a"))]


def test_lexical_stats_rebuild_never_reads_or_writes_mirror_statistics() -> None:
    from server.memory.store.term_freq import rebuild

    class NoPrivateReads(_FakeCH):
        async def query_one(self, *args, **kwargs):
            raise AssertionError("mirror statistics must not be read")

    ch = NoPrivateReads({})
    assert asyncio.run(rebuild(ch, org="o", namespace="acl-" + "1" * 24)) == {
        "knowledge": 0,
        "memory": 0,
        "sessions": 0,
        "spelling": 0,
    }
    assert ch.executed == []
