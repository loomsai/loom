"""`purge_documents`, `residue` and `unfinished_mutations` on a recording client: the
order of the purge's statements, the floors each address gets, the slices a long list of
addresses is bound in, and what a purge leaves an address written again."""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import authority_copy, ch_params
from server.core.ch import sequential_reads_active
from server.knowledge.store import document_purge
from server.knowledge.store.document_purge import FULL
from server.workers.pass_context import PassStopped
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG, NS = "acme", "team"
# A statement on a table derived from an item.
_LINKED = re.compile(rf"\bloom\.(?:{'|'.join(item_link_rows.TABLES)})\b")
REMOVED = datetime(2026, 12, 1, 12, 0)  # naive UTC, as a removal's `changed_at` reads
COPY = authority_copy.Marker("d-1", "c-1")


def _removed(doc_ids: Mapping[str, set[str]]) -> dict[str, Any]:
    """A whole purge's arguments: the doc_ids each address's removal recorded and when."""
    return {"removed_doc_ids": doc_ids, "removed_at": dict.fromkeys(doc_ids, REMOVED)}


class _World:
    """The heads, per-address rows and calls one purge sees."""

    def __init__(self, heads: Mapping[str, Mapping[str, Any]] | None = None) -> None:
        self.heads = dict(heads or {})
        # addresses written between step 0 and the deletes
        self.written_since: set[str] = set()
        self.log: list[str] = []
        self.versions: list[list[tuple[str, int]]] = []
        self.windows: list[dict[str, Any]] = []
        self.needed: set[str] = set()
        self.deleted_shas: list[list[str]] = []


def _head(revision: int, doc_id: str, *, live: bool) -> dict[str, Any]:
    return {
        "revision": revision,
        "doc_id": doc_id,
        "superseded_at": None if live else "2026-12-01 00:00:00",
    }


def _client(
    world: _World,
    *,
    versions: int = 1,
    blobs: bool = True,
    links: Path | None = None,
    retracted: Any = None,
) -> RecordingCH:
    """Step 0 and its reads answered from `world`; with `links`, the clickhouse-local
    database of the tables derived from an item, whose reads and deletes run there.
    `retracted` answers the reads of retracted keys in place of that database."""

    def per_uri(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """One row per address with a head: its revisions up to the head's, version
        100 + revision."""
        return [
            {
                "source_uri": u,
                "top": world.heads[u]["revision"],
                "vfloor": 100 + min(f, world.heads[u]["revision"] + 1),
                "blobs": [f"blob-{u}"] if blobs else [],
                "artifacts": [],
                "doc_ids": [f"old-{u}"],
            }
            for u, f in zip(params["uris"], params["revs"], strict=True)
            if u in world.heads
        ]

    def written(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"source_uri": u} for u in params["full"] if u in world.written_since]

    def chunk_versions(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"source_uri": u, "doc_version": v} for u in params["uris"] for v in range(versions)
        ]

    def datasets(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"source_uri": u, "dataset_id": f"ds-{u}"} for u in params["uris"]]

    ch = RecordingCH()
    ch.on("AS vfloor", per_uri)
    ch.on("SELECT DISTINCT source_uri FROM loom.documents", written)
    ch.on("FROM loom.document_parses", [])
    ch.on("FROM loom.chunks WHERE", chunk_versions)
    ch.on("SELECT DISTINCT source_uri, dataset_id", datasets)
    if retracted is None:  # without `links`, no link, alias or facet key is retracted
        retracted = (
            [] if links is None else (lambda sql, p: clickhouse_local.run([], sql, p, path=links))
        )
    ch.on("max(version) AS top", retracted)
    original = ch.execute

    async def execute(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        world.log.append(sql.split(" WHERE ")[0])
        if links is not None and _LINKED.search(sql):
            clickhouse_local.run([sql], "SELECT 1", params, path=links)
        await original(sql, params, **kw)

    ch.execute = execute  # type: ignore[method-assign]
    return ch


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def head_facts(org: str, ns: str, uris: list[str], *, ch: Any = None) -> dict:
        return {u: w.heads[u] for u in uris if u in w.heads}

    async def delete_versions(org: str, ns: str, part: list, *, ch: Any = None) -> None:
        w.log.append("chunks.delete_versions")
        w.versions.append(list(part))

    async def request_purge_within(spec: Any, org: str, ns: str, **kw: Any) -> None:
        w.log.append("request_purge_within")
        w.windows.append(kw)

    async def request_purge(spec: Any, org: str, ns: str, **kw: Any) -> None:
        w.log.append("request_purge")

    async def needed(org: str, ns: str, shas: list[str], *, ch: Any = None) -> set[str]:
        return set(shas) & w.needed

    async def delete(org: str, ns: str, shas: list[str], *, ch: Any = None) -> Any:
        w.log.append("blobs.delete")
        w.deleted_shas.append(list(shas))
        return document_purge.blobs.Deleted(len(shas))

    monkeypatch.setattr(document_purge.documents, "head_facts", head_facts)
    monkeypatch.setattr(document_purge.chunks, "delete_versions", delete_versions)
    monkeypatch.setattr(document_purge.index_state, "request_purge_within", request_purge_within)
    monkeypatch.setattr(document_purge.index_state, "request_purge", request_purge)
    monkeypatch.setattr(document_purge.blobs, "needed", needed)
    monkeypatch.setattr(document_purge.blobs, "delete", delete)
    monkeypatch.setattr(document_purge.pg, "enabled", lambda: False)
    return w


def _deletes(ch: RecordingCH) -> list[Any]:
    return [s for s in ch.statements(kind="execute") if s.sql.startswith("DELETE FROM")]


async def test_the_statements_run_in_their_order(world: _World) -> None:
    world.heads = {"a.md": _head(3, "A", live=False), "b.md": _head(2, "B", live=False)}
    ch = _client(world)
    result = await document_purge.purge_documents(
        ORG,
        NS,
        ["a.md", "b.md"],
        **_removed({"a.md": {"A"}, "b.md": {"B"}}),
        vectors="window",
        ch=ch,
    )
    assert result.done == ["a.md", "b.md"] and result.left == [] and not result.unremoved
    order = [
        "chunks.delete_versions",
        "DELETE FROM loom.chunk_supersessions",
        "request_purge_within",
        "DELETE FROM loom.document_parses",
        "DELETE FROM loom.discussion_turns",
        "DELETE FROM loom.knowledge_held_items",
        "DELETE FROM loom.document_anchors",
        "DELETE FROM loom.dataset_rows",
        "DELETE FROM loom.datasets",
        *(f"DELETE FROM {t}" for t in document_purge.WHOLE_ONLY),
        "blobs.delete",
        "DELETE FROM loom.link_audit_labels",
        "DELETE FROM loom.documents",
    ]
    assert world.log == order
    assert "request_purge" not in world.log
    for s in _deletes(ch):
        assert "lightweight_deletes_sync = 2" in s.sql
    turns = ch.statements("DELETE FROM loom.discussion_turns")[0]
    # a whole purge stops one past the highest revision step 0 read
    assert "revision < transform(source_uri" in turns.sql and turns.params["revs"] == [4, 3]
    assert ch.statements("DELETE FROM loom.chunk_supersessions")  # literal keys
    assert ch.statements("DELETE FROM loom.dataset_rows")[0].params["vers"] == [104, 103]


async def test_vectors_has_no_default_and_now_asks_for_the_rebuild(world: _World) -> None:
    world.heads = {"a.md": _head(3, "A", live=False)}
    ch = _client(world)
    with pytest.raises(TypeError):
        await document_purge.purge_documents(ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), ch=ch)  # type: ignore[call-arg]
    assert ch.calls == []
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="now", ch=ch
    )
    assert "request_purge" in world.log and "request_purge_within" not in world.log


async def test_step_zero_reads_one_row_per_address_of_every_version(world: _World) -> None:
    world.heads = {"a.md": _head(3, "A", live=True)}
    ch = _client(world)
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], below_revision={"a.md": 3}, vectors="window", ch=ch
    )
    read = ch.statements("AS vfloor")[0]
    assert "GROUP BY source_uri LIMIT {n:UInt32}" in read.sql and read.params["n"] == 1
    assert "FINAL" not in read.sql
    assert read.params["revs"] == [3]


async def test_per_document_floors_bind_one_statement_per_table(world: _World) -> None:
    world.heads = {"a.md": _head(4, "A", live=True), "b.md": _head(2, "B", live=True)}
    ch = _client(world)
    await document_purge.purge_documents(
        ORG, NS, ["a.md", "b.md"], below_revision={"a.md": 4, "b.md": 2}, vectors="window", ch=ch
    )
    docs = ch.statements("DELETE FROM loom.documents")
    assert len(docs) == 1
    assert docs[0].params["uris"] == ["a.md", "b.md"] and docs[0].params["revs"] == [4, 2]
    assert (
        "revision < transform(source_uri, {uris:Array(String)}, {revs:Array(UInt64)},"
        " toUInt64(0))" in docs[0].sql
    )
    # no revision column: a floored purge keeps the live documents' ingestions and marks
    assert not ch.statements("DELETE FROM loom.knowledge_ingestions")
    assert not ch.statements("DELETE FROM loom.document_marks")
    with pytest.raises(ValueError, match="c.md"):
        await document_purge.purge_documents(
            ORG, NS, ["a.md", "c.md"], below_revision={"a.md": 4}, vectors="window", ch=ch
        )


async def test_a_floor_of_full_is_refused_before_any_statement(world: _World) -> None:
    """A floor of `FULL` would purge the address whole, which needs the removal's doc_ids
    and time."""
    world.heads = {"a.md": _head(4, "A", live=False)}
    ch = _client(world)
    for floor in (FULL, FULL + 1):
        with pytest.raises(ValueError, match="a.md"):
            await document_purge.purge_documents(
                ORG, NS, ["a.md"], below_revision={"a.md": floor}, vectors="window", ch=ch
            )
        with pytest.raises(ValueError, match="a.md"):
            await document_purge.residue(ORG, NS, ["a.md"], below_revision={"a.md": floor}, ch=ch)
    assert ch.calls == []


async def test_a_floor_above_the_live_head_is_lowered_to_it(world: _World) -> None:
    world.heads = {"a.md": _head(4, "A", live=True)}
    ch = _client(world)
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], below_revision={"a.md": 9}, vectors="window", ch=ch
    )
    assert ch.statements("DELETE FROM loom.documents")[0].params["revs"] == [4]


async def test_a_live_head_written_again_keeps_its_revision(world: _World) -> None:
    world.heads = {"a.md": _head(3, "B", live=True)}
    ch = _client(world)
    result = await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
    )
    assert result.done == ["a.md"]
    for s in _deletes(ch):
        if "revs" in s.params:
            assert s.params["revs"] == [3]
    assert not ch.statements("DELETE FROM loom.knowledge_ingestions")


async def test_a_live_head_with_the_removed_doc_id_is_never_named(world: _World) -> None:
    world.heads = {"a.md": _head(3, "A", live=True)}
    ch = _client(world)
    result = await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
    )
    assert result.unremoved == ["a.md"] and result.left == ["a.md"] and result.done == []
    assert ch.calls == [] and world.log == []
    # tombstoned, then purged whole
    world.heads = {"a.md": _head(4, "A", live=False)}
    result = await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
    )
    assert result.done == ["a.md"]
    assert ch.statements("DELETE FROM loom.documents")[0].params["revs"] == [5]


async def test_written_and_deleted_again_keeps_its_own_restore(world: _World) -> None:
    world.heads = {"a.md": _head(5, "B", live=False)}
    ch = _client(world)
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
    )
    assert ch.statements("DELETE FROM loom.documents")[0].params["revs"] == [5]


async def test_a_version_written_after_step_zero_stays(world: _World) -> None:
    """A write between step 0 and the deletes numbers above every revision step 0 read:
    no floor reaches it, and the tables with no revision column leave the address."""
    world.heads = {"a.md": _head(3, "A", live=False), "b.md": _head(2, "B", live=False)}
    world.written_since = {"a.md"}
    ch = _client(world)
    result = await document_purge.purge_documents(
        ORG,
        NS,
        ["a.md", "b.md"],
        **_removed({"a.md": {"A"}, "b.md": {"B"}}),
        vectors="window",
        ch=ch,
    )
    assert result.done == ["a.md", "b.md"]
    (since,) = ch.statements("SELECT DISTINCT source_uri FROM loom.documents")
    assert since.params["full"] == ["a.md", "b.md"] and since.params["seen"] == [4, 3]
    for table in document_purge.WHOLE_ONLY:
        (delete,) = ch.statements(f"DELETE FROM {table}")
        assert delete.params["full"] == ["b.md"]
    assert ch.statements("DELETE FROM loom.documents")[0].params["revs"] == [4, 3]


async def test_a_job_or_draft_written_since_the_removal_stays(world: _World) -> None:
    """A re-upload queued after the removal, or a draft of a new document at the address,
    has no `loom.documents` row yet: the tables a new write reaches first lose only what
    was written before each address's removal; the others every row of the address."""
    world.heads = {"a.md": _head(3, "A", live=False), "b.md": _head(2, "B", live=False)}
    later = datetime(2026, 12, 2, 8, 30)
    ch = _client(world)
    await document_purge.purge_documents(
        ORG,
        NS,
        ["a.md", "b.md"],
        removed_doc_ids={"a.md": {"A"}, "b.md": {"B"}},
        removed_at={"a.md": REMOVED, "b.md": later},
        vectors="window",
        ch=ch,
    )
    assert set(document_purge.WRITTEN_FIRST) < set(document_purge.WHOLE_ONLY)
    for table in document_purge.WHOLE_ONLY:
        (delete,) = ch.statements(f"DELETE FROM {table}")
        if table in document_purge.WRITTEN_FIRST:
            assert " AND created_at < transform(source_uri, {full:Array(String)}," in delete.sql
            assert delete.params["removed_at"] == [REMOVED, later]
        else:
            assert "created_at" not in delete.sql and "removed_at" not in delete.params
    counting = _residue_client({})
    left = await document_purge.residue_by_uri(
        ORG,
        NS,
        ["a.md", "b.md"],
        removed_doc_ids={"a.md": {"A"}, "b.md": {"B"}},
        removed_at={"a.md": REMOVED, "b.md": later},
        ch=counting,
    )
    assert left == {}
    (counted,) = counting.statements("count() AS n FROM loom.knowledge_ingestions")
    assert "created_at < transform" in counted.sql
    assert counted.params["removed_at"] == [REMOVED, later]


def _job(name: str, uri: str, created_at: datetime) -> dict[str, Any]:
    """A pending ingestion job of the address, queued at `created_at`."""
    return {
        "org": ORG,
        "namespace": NS,
        "ingestion_id": str(uuid.uuid5(uuid.NAMESPACE_URL, name)),
        "source_uri": uri,
        "upload_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"upload-{name}")),
        "sha256": "f" * 64,
        "state": "pending",
        "created_at": created_at,
        "version": 1,
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_job_queued_since_the_removal_survives_the_purge_on_clickhouse(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The ingestion statements run on clickhouse-local over the production table: the
    job queued before the removal goes, and a re-upload queued after it, before the pass
    or between step 0 and the deletes, stays; the residue then reads clean."""
    jobs = KeptCH(tmp_path, ddl("knowledge_ingestions"))
    table = "loom.knowledge_ingestions"
    await jobs.insert(
        table,
        [
            _job("of-the-removed", "a.md", REMOVED - timedelta(hours=1)),
            _job("after-the-removal", "a.md", REMOVED + timedelta(hours=1)),
        ],
    )
    world.heads = {"a.md": _head(3, "A", live=False)}
    ch = _client(world)
    recorded = ch.execute

    async def execute(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        if table in sql:
            await jobs.execute(sql, params)
        await recorded(sql, params, **kw)

    ch.execute = execute  # type: ignore[method-assign]
    purge_slice = document_purge._purge_slice

    async def queue_then_purge(*args: Any, **kw: Any) -> int:
        now = datetime.now(UTC).replace(tzinfo=None)
        await jobs.insert(table, [_job("while-the-purge-runs", "a.md", now)])
        return await purge_slice(*args, **kw)

    monkeypatch.setattr(document_purge, "_purge_slice", queue_then_purge)
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
    )
    left = await jobs.query_all(f"SELECT ingestion_id FROM {table} FINAL")
    assert {str(r["ingestion_id"]) for r in left} == {
        _job("after-the-removal", "a.md", REMOVED)["ingestion_id"],
        _job("while-the-purge-runs", "a.md", REMOVED)["ingestion_id"],
    }

    counting = RecordingCH().on("AS vfloor", []).on("AS pfloor", [])
    counting.on(
        f"count() AS n FROM {table} ",
        lambda sql, params: clickhouse_local.run([], sql, params, path=tmp_path),
    )
    counting.on("count() AS n FROM", [])
    assert (
        await document_purge.residue(ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), ch=counting)
        == {}
    )
    assert counting.statements(f"count() AS n FROM {table} ")


def _proposal(
    proposal_id: str, decided_in: str, quoted_in: str, uri: str, version: int
) -> dict[str, Any]:
    """A version of a decision proposal held in `decided_in` that quotes `uri` of
    `quoted_in`."""
    return {
        "org": ORG,
        "namespace": decided_in,
        "memory_key": f"decision:{proposal_id}",
        "proposal_id": proposal_id,
        "said_at": REMOVED - timedelta(days=1),
        "doc_namespace": quoted_in,
        "source_uri": uri,
        "quotes": '[{"text": "we keep the sessions in the store"}]',
        "state": "pending",
        "version": version,
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_whole_purge_deletes_the_proposals_quoting_the_document_on_clickhouse(
    world: _World, tmp_path: Path
) -> None:
    """A proposal holds its source's quotes. The statement runs on clickhouse-local over
    the production table: a whole purge deletes every version of each proposal quoting
    the address, whichever namespace holds its decision, and keeps one quoting another
    address, or the same address of another namespace; the residue then reads clean."""
    table = "loom.decision_proposals"
    proposals = KeptCH(tmp_path, ddl("decision_proposals"))
    await proposals.insert(
        table,
        [
            _proposal("p1", "decisions", NS, "a.md", 1),
            _proposal("p1", "decisions", NS, "a.md", 2),
            _proposal("p2", NS, NS, "a.md", 1),
            _proposal("p3", NS, NS, "b.md", 1),
            _proposal("p4", NS, "other", "a.md", 1),
        ],
    )
    world.heads = {"a.md": _head(3, "A", live=False)}
    ch = _client(world)
    recorded = ch.execute

    async def execute(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        if table in sql:
            await proposals.execute(sql, params)
        await recorded(sql, params, **kw)

    ch.execute = execute  # type: ignore[method-assign]
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
    )
    left = await proposals.query_all(f"SELECT DISTINCT proposal_id FROM {table}")
    assert sorted(str(r["proposal_id"]) for r in left) == ["p3", "p4"]

    counting = RecordingCH().on("AS vfloor", []).on("AS pfloor", [])
    counting.on(
        f"count() AS n FROM {table} ",
        lambda sql, params: clickhouse_local.run([], sql, params, path=tmp_path),
    )
    counting.on("count() AS n FROM", [])
    assert (
        await document_purge.residue(ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), ch=counting)
        == {}
    )
    assert counting.statements(f"count() AS n FROM {table} ")


async def test_an_address_the_postgres_lock_finds_written_keeps_its_rows(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write committed to Postgres since step 0 and not yet in ClickHouse: the head lock
    answers it, so the tables with no revision column leave the address, and an address
    step 0 found nothing of keeps every row: no ClickHouse delete names its chunk
    versions or datasets, and each floor it binds is 0."""
    world.heads = {"a.md": _head(3, "A", live=False)}
    sent: list[dict[str, Any]] = []

    async def delete_pg(org: str, ns: str, uris: list[str], **kw: Any) -> set[str]:
        sent.append({"uris": list(uris), **kw})
        return {"gone.md"}

    monkeypatch.setattr(document_purge.pg, "enabled", lambda: True)
    monkeypatch.setattr(document_purge.pg_documents, "delete_pg_knowledge_by_uris", delete_pg)
    ch = _client(world)
    await document_purge.purge_documents(
        ORG,
        NS,
        ["a.md", "gone.md"],
        **_removed({"a.md": {"A"}, "gone.md": {"G"}}),
        vectors="window",
        ch=ch,
    )
    (call,) = sent
    assert call["uris"] == ["a.md", "gone.md"] and call["whole"] == [True, True]
    assert call["removed_at"] == [REMOVED, REMOVED]
    for table in document_purge.WHOLE_ONLY:
        assert ch.statements(f"DELETE FROM {table}")[0].params["full"] == ["a.md"]
    assert world.versions == [[("a.md", 0)]]
    for table, floor in (
        ("loom.document_parses", "revs"),
        ("loom.discussion_turns", "revs"),
        ("loom.document_anchors", "pvers"),
        ("loom.datasets", "revs"),
        ("loom.documents", "revs"),
    ):
        (delete,) = ch.statements(f"DELETE FROM {table}")
        assert dict(zip(delete.params["uris"], delete.params[floor], strict=True))["gone.md"] == 0
    (rows,) = ch.statements("DELETE FROM loom.dataset_rows")
    assert rows.params["ids"] == ["ds-a.md"] and rows.params["vers"][1] == 0
    assert ch.statements("DELETE FROM loom.documents")[0].params["revs"] == [4, 0]


async def test_an_address_found_empty_and_written_since_keeps_its_rows(world: _World) -> None:
    """Step 0 found no head and no row (an earlier pass deleted them): its floor is every
    version, so a row written since keeps its address out of the documents delete."""
    world.written_since = {"gone.md"}
    ch = _client(world)
    await document_purge.purge_documents(
        ORG, NS, ["gone.md"], **_removed({"gone.md": {"A"}}), vectors="window", ch=ch
    )
    assert ch.statements("SELECT DISTINCT source_uri FROM loom.documents")[0].params["seen"] == [0]
    assert not ch.statements("DELETE FROM loom.knowledge_ingestions")
    assert ch.statements("DELETE FROM loom.documents")[0].params["revs"] == [0]
    assert ch.statements("DELETE FROM loom.document_parses")[0].params["revs"] == [FULL]


async def test_a_whole_purge_names_the_removed_doc_ids_and_when(world: _World) -> None:
    ch = _client(world)
    with pytest.raises(ValueError):
        await document_purge.purge_documents(ORG, NS, ["a.md"], vectors="window", ch=ch)
    with pytest.raises(ValueError):
        await document_purge.purge_documents(
            ORG, NS, ["a.md"], removed_doc_ids={"a.md": {"A"}}, vectors="window", ch=ch
        )
    with pytest.raises(ValueError):
        await document_purge.residue(ORG, NS, ["a.md"], removed_doc_ids={"a.md": {"A"}}, ch=ch)
    assert ch.calls == []


async def test_a_mixed_batch_purges_ingestions_of_the_whole_address_only(world: _World) -> None:
    world.heads = {"x.md": _head(1, "X", live=False), "y.md": _head(2, "Y", live=True)}
    ch = _client(world)
    await document_purge.purge_documents(
        ORG,
        NS,
        ["x.md", "y.md"],
        **_removed({"x.md": {"X"}, "y.md": {"A"}}),
        vectors="window",
        ch=ch,
    )
    assert ch.statements("DELETE FROM loom.documents")[0].params["revs"] == [2, 2]
    ingestions = ch.statements("DELETE FROM loom.knowledge_ingestions")
    assert len(ingestions) == 1 and ingestions[0].params["full"] == ["x.md"]


async def test_decided_held_rows_move_to_the_floor_of_a_kept_document_only(
    world: _World,
) -> None:
    """One statement, before the held rows' delete, names each address whose head stays
    with its floor: a whole purge's address is not carried, and a floored purge's are. It
    reads with sequential consistency, so a decision inserted just before is carried."""
    world.heads = {"x.md": _head(1, "X", live=False), "y.md": _head(2, "Y", live=True)}
    ch = _client(world)
    sequential: list[bool] = []
    recorded = ch.execute

    async def execute(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        if sql.startswith("INSERT INTO loom.knowledge_held_items"):
            sequential.append(sequential_reads_active())
        await recorded(sql, params, **kw)

    ch.execute = execute  # type: ignore[method-assign]
    await document_purge.purge_documents(
        ORG,
        NS,
        ["x.md", "y.md"],
        **_removed({"x.md": {"X"}, "y.md": {"A"}}),
        vectors="window",
        ch=ch,
    )
    (carry,) = ch.statements("INSERT INTO loom.knowledge_held_items")
    assert (carry.params["uris"], carry.params["revs"]) == (["y.md"], [2])
    assert "state != 'held'" in carry.sql and "FINAL" in carry.sql and sequential == [True]
    held = [step.split(" ")[0] for step in world.log if "FROM loom.knowledge_held_items" in step]
    assert held == ["INSERT", "DELETE"]
    whole = _client(world)
    await document_purge.purge_documents(
        ORG, NS, ["x.md"], **_removed({"x.md": {"X"}}), vectors="window", ch=whole
    )
    assert not whole.statements("INSERT INTO")


def _held(uri: str, key: str, revision: int, state: str, version: int) -> dict[str, Any]:
    """A held row of `uri`'s value `key`, at `revision`, with its value sealed and a
    preview unless a purge emptied them."""
    kept = state != "purged"
    return {
        "org": ORG,
        "namespace": NS,
        "source_uri": uri,
        "match_hmac": key,
        "item_id": f"id-{key}",
        "placeholder_ref": key,
        "kind": "api_key",
        "revision": revision,
        "char_starts": [4],
        "preview": "use [secret held: api_key]" if kept else "",
        "sealed_span": "sealed" if kept else "",
        "state": state,
        "version": version,
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_purge_below_a_kept_head_keeps_each_decision_without_its_text_on_clickhouse(
    world: _World, tmp_path: Path
) -> None:
    """The held rows' statements run on clickhouse-local over the production table: below
    a kept head's floor a released or purged row is stored at the floor, newer, without
    places, sealed value or preview, and a held row goes; a whole purge takes every row.
    The residue then reads clean."""
    table = "loom.knowledge_held_items"
    held = KeptCH(tmp_path, ddl("knowledge_held_items"))
    await held.insert(
        table,
        [
            _held("a.md", "k1", 1, "released", 1),
            _held("a.md", "k2", 2, "purged", 2),
            _held("a.md", "k3", 2, "held", 3),
            _held("a.md", "k4", 3, "held", 4),
            _held("b.md", "k5", 1, "released", 5),
        ],
    )
    world.heads = {"a.md": _head(3, "A", live=True), "b.md": _head(1, "B", live=False)}
    ch = _client(world)
    recorded = ch.execute

    async def execute(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        if table in sql:
            await held.execute(sql, params)
        await recorded(sql, params, **kw)

    ch.execute = execute  # type: ignore[method-assign]
    removed = _removed({"a.md": {"old"}, "b.md": {"B"}})
    await document_purge.purge_documents(
        ORG, NS, ["a.md", "b.md"], **removed, vectors="window", ch=ch
    )
    # Every version left, not only the newest: what is below a floor is gone.
    rows = await held.query_all(
        "SELECT match_hmac, toUInt32(revision) AS revision, state, char_starts, preview,"
        f" sealed_span, version > 5 AS newer FROM {table} ORDER BY match_hmac"
    )
    decided = {"char_starts": [], "preview": "", "sealed_span": ""}
    assert rows == [
        {"match_hmac": "k1", "revision": 3, "state": "released", **decided, "newer": 1},
        {"match_hmac": "k2", "revision": 3, "state": "purged", **decided, "newer": 1},
        {
            "match_hmac": "k4",
            "revision": 3,
            "state": "held",
            "char_starts": [4],
            "preview": "use [secret held: api_key]",
            "sealed_span": "sealed",
            "newer": 0,
        },
    ]

    counting = RecordingCH().on("AS vfloor", []).on("AS pfloor", [])
    counting.on(
        f"count() AS n FROM {table} ",
        lambda sql, params: clickhouse_local.run([], sql, params, path=tmp_path),
    )
    counting.on("count() AS n FROM", []).on("1 AS n FROM loom.item_derivations", [])
    assert await document_purge.residue(ORG, NS, ["a.md", "b.md"], **removed, ch=counting) == {}
    assert counting.statements(f"count() AS n FROM {table} ")


async def test_a_shared_original_stays(world: _World) -> None:
    world.heads = {"a.md": _head(1, "A", live=False)}
    world.needed = {"blob-a.md"}
    ch = _client(world)
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
    )
    assert world.deleted_shas == []


async def test_a_repeat_sends_the_same_statements(world: _World) -> None:
    world.heads = {"a.md": _head(1, "A", live=False)}
    ch = _client(world)
    for _ in range(2):
        await document_purge.purge_documents(
            ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
        )
    sent = [(s.sql, sorted(map(str, s.params.items()))) for s in ch.calls]
    half = len(sent) // 2
    assert sent[:half] == sent[half:]


async def test_long_addresses_go_in_slices_that_fit_one_field(world: _World) -> None:
    uris = [f"{i:04d}/" + "x" * 195 for i in range(1000)]
    world.heads = {u: _head(1, "A", live=False) for u in uris}
    ch = _client(world, versions=3)
    result = await document_purge.purge_documents(
        ORG, NS, uris, **_removed({u: {"A"} for u in uris}), vectors="window", ch=ch
    )
    assert sorted(result.done) == sorted(uris)
    for s in ch.calls:
        for value in s.params.values():
            if isinstance(value, list):
                assert ch_params.rendered_width(value) <= ch_params.FIELD_BYTES
    slices = ch.statements("DELETE FROM loom.documents")
    assert len(slices) == 4
    assert world.log.count("request_purge_within") == 4
    # each slice runs every step before the next starts
    assert world.log.index("DELETE FROM loom.documents") < max(
        i for i, step in enumerate(world.log) if step == "chunks.delete_versions"
    )
    for part in world.versions:
        assert ch_params.rendered_width(part) <= ch_params.FIELD_BYTES


async def test_a_failing_slice_reaches_the_caller(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    uris = [f"{i:04d}/" + "x" * 195 for i in range(400)]
    world.heads = {u: _head(1, "A", live=False) for u in uris}
    ch = _client(world)
    turns = 0
    execute = ch.execute

    async def failing(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        nonlocal turns
        if "discussion_turns" in sql:
            turns += 1
            if turns == 2:
                raise RuntimeError("the second slice's turns delete failed")
        await execute(sql, params, **kw)

    ch.execute = failing  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await document_purge.purge_documents(
            ORG, NS, uris, **_removed({u: {"A"} for u in uris}), vectors="window", ch=ch
        )
    assert len(ch.statements("DELETE FROM loom.documents")) == 1


def _pre_copy(
    monkeypatch: pytest.MonkeyPatch,
    world: _World,
    *,
    marked: bool = True,
    held: Mapping[str, int] | None = None,
    refuses: bool = False,
) -> list[tuple[str, Any]]:
    """A `loom authority migrate` pre-copy, when `marked`, holding `held` heads of each
    address: each marker read (with its client), removal and count from it, the removal
    logged with the purge's steps too. `refuses`: its Postgres refuses the removal."""
    calls: list[tuple[str, Any]] = []
    heads = dict(held or {})

    async def marker(ch: Any = None) -> authority_copy.Marker | None:
        calls.append(("marker", ch))
        return COPY if marked else None

    async def forget(copy: authority_copy.Marker, org: str, namespaces: list[str]) -> int:
        world.log.append("authority_copy.forget")
        calls.append(("forget", (copy, org, namespaces)))
        if refuses:
            raise RuntimeError("the copy's Postgres refused the removal")
        return 2

    async def address_residue(
        copy: authority_copy.Marker,
        org: str,
        ns: str,
        uris: list[str],
        floors: list[int],
        version_floors: list[int],
    ) -> list[tuple[str, str, int]]:
        calls.append(("address_residue", (copy, org, ns, list(uris), floors, version_floors)))
        return [(u, "copy:loom.knowledge_heads", heads[u]) for u in uris if u in heads]

    monkeypatch.setattr(authority_copy, "marker", marker)
    monkeypatch.setattr(authority_copy, "forget", forget)
    monkeypatch.setattr(authority_copy, "address_residue", address_residue)
    return calls


async def test_a_purge_takes_the_namespace_out_of_a_pre_copy_after_every_delete(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a purge under the ClickHouse authority leaves a purged document's head in
    a `loom authority migrate` pre-copy, or removes it before a ClickHouse delete a pass
    could still copy it back from."""
    uris = [f"{i:04d}/" + "x" * 195 for i in range(400)]
    world.heads = {u: _head(1, "A", live=False) for u in uris}
    calls = _pre_copy(monkeypatch, world)
    ch = _client(world)
    result = await document_purge.purge_documents(
        ORG, NS, uris, **_removed({u: {"A"} for u in uris}), vectors="window", ch=ch
    )
    assert sorted(result.done) == sorted(uris)
    assert world.log.count("DELETE FROM loom.documents") == 2  # two slices
    assert world.log[-2:] == ["DELETE FROM loom.documents", "authority_copy.forget"]
    assert calls == [("marker", ch), ("forget", (COPY, ORG, [NS]))]


async def test_a_floored_purge_takes_the_namespace_out_of_a_pre_copy_after_every_delete(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a purge of the versions below a live head (a speaker erasure's, a
    release's or a Slack sync's) leaves them in a `loom authority migrate` pre-copy, or
    removes the namespace before a ClickHouse delete."""
    world.heads = {"a.md": _head(3, "A", live=True)}
    calls = _pre_copy(monkeypatch, world)
    ch = _client(world)
    result = await document_purge.purge_documents(
        ORG, NS, ["a.md"], below_revision={"a.md": 3}, vectors="window", ch=ch
    )
    assert result.done == ["a.md"]
    assert world.log[-2:] == ["DELETE FROM loom.documents", "authority_copy.forget"]
    assert calls == [("marker", ch), ("forget", (COPY, ORG, [NS]))]


async def test_a_floored_purge_that_raised_after_a_delete_takes_the_namespace_out_of_a_pre_copy(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a purge below a live head that raised after a ClickHouse delete leaves the
    versions it deleted in a `loom authority migrate` pre-copy until it runs again."""
    world.heads = {"a.md": _head(3, "A", live=True)}
    calls = _pre_copy(monkeypatch, world)
    ch = _client(world)
    execute = ch.execute

    async def failing(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        if sql.startswith("DELETE FROM loom.documents"):
            raise RuntimeError("the documents delete failed")
        await execute(sql, params, **kw)

    ch.execute = failing  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="the documents delete failed"):
        await document_purge.purge_documents(
            ORG, NS, ["a.md"], below_revision={"a.md": 3}, vectors="window", ch=ch
        )
    assert any(e.startswith("DELETE FROM") for e in world.log)
    assert world.log[-1] == "authority_copy.forget"
    assert calls == [("marker", ch), ("forget", (COPY, ORG, [NS]))]


async def test_a_purge_without_a_pre_copy_reads_the_marker_and_removes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads = {"a.md": _head(1, "A", live=False)}
    calls = _pre_copy(monkeypatch, world, marked=False)
    ch = _client(world)
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
    )
    assert calls == [("marker", ch)]
    assert "authority_copy.forget" not in world.log


async def test_a_purge_that_names_no_address_leaves_a_pre_copy(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads = {"a.md": _head(3, "A", live=True)}
    calls = _pre_copy(monkeypatch, world)
    ch = _client(world)
    result = await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
    )
    assert result.done == [] and result.unremoved == ["a.md"]
    assert calls == [] and world.log == []


@pytest.mark.authority_copy
async def test_under_the_postgres_authority_a_purge_reaches_no_pre_copy(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Postgres authority's tables are the copy: a purge deletes from them first, and
    neither the purge nor its residue removes from or counts a pre-copy, whose marker is not
    read (the fakes' clients answer no marker query)."""
    world.heads = {"a.md": _head(1, "A", live=False)}
    real_marker = authority_copy.marker
    calls = _pre_copy(monkeypatch, world, held={"a.md": 1})
    monkeypatch.setattr(authority_copy, "marker", real_marker)

    async def delete_pg(org: str, ns: str, uris: list[str], **kw: Any) -> set[str]:
        return set()

    async def purge_residue(*_: Any) -> list[tuple[str, str, int]]:
        return []

    monkeypatch.setattr(document_purge.pg, "enabled", lambda: True)
    monkeypatch.setattr(document_purge.pg_documents, "delete_pg_knowledge_by_uris", delete_pg)
    monkeypatch.setattr(document_purge.pg_documents, "purge_residue", purge_residue)
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=_client(world)
    )
    left = await document_purge.residue_by_uri(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), ch=_residue_client({})
    )
    assert left == {} and calls == []


async def test_a_pre_copy_that_refuses_the_removal_fails_the_purge(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker then leaves the batch `removed`, and its next walk purges it again, which
    removes the namespace again; the ClickHouse deletes sent stand."""
    world.heads = {"a.md": _head(1, "A", live=False)}
    _pre_copy(monkeypatch, world, refuses=True)
    ch = _client(world)
    with pytest.raises(RuntimeError, match="refused the removal"):
        await document_purge.purge_documents(
            ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
        )
    assert ch.statements("DELETE FROM loom.documents")


async def test_a_purge_whose_later_slice_fails_still_takes_the_namespace_out_of_a_pre_copy(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a purge that raised after a slice's deletes leaves the purged documents'
    heads in a `loom authority migrate` pre-copy for as long as the failing slice fails."""
    uris = [f"{i:04d}/" + "x" * 195 for i in range(400)]
    world.heads = {u: _head(1, "A", live=False) for u in uris}
    calls = _pre_copy(monkeypatch, world)
    ch = _client(world)
    turns = 0
    execute = ch.execute

    async def failing(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        nonlocal turns
        if "discussion_turns" in sql:
            turns += 1
            if turns == 2:
                raise RuntimeError("the second slice's turns delete failed")
        await execute(sql, params, **kw)

    ch.execute = failing  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="second slice"):
        await document_purge.purge_documents(
            ORG, NS, uris, **_removed({u: {"A"} for u in uris}), vectors="window", ch=ch
        )
    assert len(ch.statements("DELETE FROM loom.documents")) == 1
    assert calls == [("marker", ch), ("forget", (COPY, ORG, [NS]))]
    assert world.log[-1] == "authority_copy.forget"


async def test_a_stopped_purge_leaves_the_pre_copy_to_its_next_walk(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopped pass ends at once, with no removal from the copy: its next walk purges the
    batch again, and removes the namespace then."""
    world.heads = {"a.md": _head(1, "A", live=False)}
    calls = _pre_copy(monkeypatch, world)
    ch = _client(world)
    execute = ch.execute

    async def stopping(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        if "discussion_turns" in sql:
            raise PassStopped
        await execute(sql, params, **kw)

    ch.execute = stopping  # type: ignore[method-assign]
    with pytest.raises(PassStopped):
        await document_purge.purge_documents(
            ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
        )
    assert calls == []


async def test_a_purge_whose_bucket_refuses_takes_the_namespace_out_of_a_pre_copy(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a one-slice purge that raised after its deletes, here at the bucket's
    refusal of the originals' delete, after `loom.datasets` went and before
    `loom.documents`, leaves the copy holding catalog rows ClickHouse no longer has."""
    world.heads = {"a.md": _head(1, "A", live=False)}
    calls = _pre_copy(monkeypatch, world)
    refused = document_purge.blobs.objects.ObjectStoreError(
        "object store delete failed (AccessDenied)", operation="delete"
    )

    async def delete(org: str, ns: str, shas: list[str], *, ch: Any = None) -> Any:
        world.log.append("blobs.delete")
        return document_purge.blobs.Deleted(0, error=refused)

    monkeypatch.setattr(document_purge.blobs, "delete", delete)
    ch = _client(world)
    with pytest.raises(document_purge.blobs.objects.ObjectStoreError) as raised:
        await document_purge.purge_documents(
            ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
        )
    assert raised.value is refused
    assert "DELETE FROM loom.documents" not in world.log
    assert world.log.index("DELETE FROM loom.datasets") < world.log.index("blobs.delete")
    assert world.log[-2:] == ["blobs.delete", "authority_copy.forget"]
    assert calls == [("marker", ch), ("forget", (COPY, ORG, [NS]))]


async def test_a_purge_that_raised_before_any_delete_leaves_a_pre_copy_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a purge whose first read raised, having sent no delete, still reads the
    marker and takes the namespace out of the copy, to be copied again for nothing."""
    world.heads = {"a.md": _head(1, "A", live=False)}
    calls = _pre_copy(monkeypatch, world)

    async def head_facts(*_: Any, **__: Any) -> dict:
        raise RuntimeError("the head read failed")

    monkeypatch.setattr(document_purge.documents, "head_facts", head_facts)
    with pytest.raises(RuntimeError, match="the head read failed"):
        await document_purge.purge_documents(
            ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=_client(world)
        )
    assert calls == []
    assert not any(e.startswith("DELETE") for e in world.log)


async def test_a_failed_removal_after_a_failed_slice_raises_the_slices_own_error(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the copy's removal, failing on a purge's exception path, replaces the
    purge's own error, which the worker's log line and the pass's notes then never name."""
    world.heads = {"a.md": _head(1, "A", live=False)}
    _pre_copy(monkeypatch, world, refuses=True)
    ch = _client(world)
    execute = ch.execute

    async def failing(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        if "discussion_turns" in sql:
            raise RuntimeError("the turns delete failed")
        await execute(sql, params, **kw)

    ch.execute = failing  # type: ignore[method-assign]
    with (
        caplog.at_level(logging.WARNING, logger=document_purge.__name__),
        pytest.raises(RuntimeError, match="the turns delete failed"),
    ):
        await document_purge.purge_documents(
            ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
        )
    assert world.log[-1] == "authority_copy.forget"
    assert "stays in the pre-copy until the next walk: RuntimeError" in caplog.text


async def test_a_retry_whose_rows_are_gone_still_takes_the_namespace_out_of_a_pre_copy(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a purge called again after a removal from the copy failed, with its
    ClickHouse rows already deleted, no longer names the address, and so leaves the copy."""
    world.heads = {}
    calls = _pre_copy(monkeypatch, world)
    ch = _client(world)
    result = await document_purge.purge_documents(
        ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), vectors="window", ch=ch
    )
    assert result.done == ["a.md"]
    assert calls == [("marker", ch), ("forget", (COPY, ORG, [NS]))]


async def test_residue_counts_what_a_pre_copy_holds_of_each_address(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    uris = [f"{i:04d}/" + "x" * 195 for i in range(400)]
    world.heads = {u: _head(1, "A", live=False) for u in uris}
    calls = _pre_copy(monkeypatch, world, held={uris[0]: 1, uris[-1]: 2})
    ch = _residue_client({}, vfloors={u: 5 for u in uris})
    left = await document_purge.residue_by_uri(
        ORG, NS, uris, **_removed({u: {"A"} for u in uris}), ch=ch
    )
    assert left == {
        uris[0]: {"copy:loom.knowledge_heads": 1},
        uris[-1]: {"copy:loom.knowledge_heads": 2},
    }
    # the marker read once, through the residue's client; the copy counted per slice
    assert [name for name, _ in calls] == ["marker", "address_residue", "address_residue"]
    assert calls[0] == ("marker", ch)
    counted = [args for _, args in calls[1:]]
    assert all(args[:3] == (COPY, ORG, NS) for args in counted)
    assert [u for args in counted for u in args[3]] == uris
    # each address's floors, as the ClickHouse counts bind them: one past the tombstone's
    # revision, and the version floor step 0 read, not the parse floor (none read: FULL)
    assert all(args[4] == [2] * len(args[3]) for args in counted)
    assert all(args[5] == [5] * len(args[3]) for args in counted)


async def test_residue_of_a_floored_purge_counts_what_a_pre_copy_holds_below_the_floor(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the residue of a purge below a live head (a speaker erasure's census)
    leaves a pre-copy uncounted, or binds it floors other than the ClickHouse counts'."""
    world.heads = {"a.md": _head(3, "A", live=True)}
    calls = _pre_copy(monkeypatch, world, held={"a.md": 1})
    ch = _residue_client({}, vfloors={"a.md": 5})
    left = await document_purge.residue_by_uri(ORG, NS, ["a.md"], below_revision={"a.md": 9}, ch=ch)
    assert left == {"a.md": {"copy:loom.knowledge_heads": 1}}
    # the floor lowered to the live head's revision, and the version floor step 0 read
    assert calls == [("marker", ch), ("address_residue", (COPY, ORG, NS, ["a.md"], [3], [5]))]


async def test_residue_without_a_pre_copy_counts_none(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads = {"a.md": _head(1, "A", live=False)}
    calls = _pre_copy(monkeypatch, world, marked=False, held={"a.md": 1})
    ch = _residue_client({})
    assert (
        await document_purge.residue_by_uri(ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), ch=ch)
        == {}
    )
    assert calls == [("marker", ch)]


async def test_residue_of_no_address_reads_no_marker(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the residue of a walk whose purge named no address reads the marker: a
    failing read (two markers, ClickHouse down) would then fail a walk that touched nothing.
    """
    calls = _pre_copy(monkeypatch, world)
    assert await document_purge.residue_by_uri(ORG, NS, [], ch=_residue_client({})) == {}
    assert calls == []


def _residue_client(
    left: Mapping[str, list[dict[str, Any]]],
    vfloors: Mapping[str, int] | None = None,
    *,
    links: Path | None = None,
) -> RecordingCH:
    """Step 0 finds a version floor for each address of `vfloors` and no parse; each table
    of `left` answers its rows, every other count none. With `links`, every count of a
    table derived from an item runs on that clickhouse-local database."""
    ch = RecordingCH()
    if links is not None:
        ch.on(_LINKED, lambda sql, p: clickhouse_local.run([], sql, p, path=links))
    ch.on(
        "AS vfloor",
        [
            {"source_uri": u, "vfloor": v, "blobs": [], "artifacts": [], "doc_ids": []}
            for u, v in (vfloors or {}).items()
        ],
    )
    ch.on("AS pfloor", [])
    for table, rows in left.items():
        ch.on(f"count() AS n FROM {table} ", rows)
    ch.on("count() AS n FROM", [])
    ch.on("1 AS n FROM loom.item_derivations", [])
    return ch


async def test_residue_counts_what_is_below_the_floor(world: _World) -> None:
    world.heads = {"a.md": _head(4, "A", live=True)}
    ch = _residue_client({"loom.chunks": [{"source_uri": "a.md", "n": 1}]})
    left = await document_purge.residue(ORG, NS, ["a.md"], below_revision={"a.md": 4}, ch=ch)
    assert left == {"loom.chunks": 1}
    assert not ch.statements("FROM loom.knowledge_ingestions")
    assert not ch.statements("FROM loom.document_marks")


async def test_residue_counts_a_leftover_mark_of_a_whole_purge(world: _World) -> None:
    world.heads = {"a.md": _head(1, "A", live=False), "b.md": _head(4, "B", live=True)}
    ch = _residue_client({"loom.document_marks": [{"source_uri": "a.md", "n": 1}]})
    left = await document_purge.residue_by_uri(
        ORG, NS, ["a.md", "b.md"], **_removed({"a.md": {"A"}, "b.md": {"A"}}), ch=ch
    )
    assert left == {"a.md": {"loom.document_marks": 1}}
    assert ch.statements("FROM loom.document_marks")[0].params["full"] == ["a.md"]


async def test_residue_of_an_address_written_again_is_clean(world: _World) -> None:
    world.heads = {"a.md": _head(3, "B", live=True)}
    ch = _residue_client({})
    assert await document_purge.residue(ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), ch=ch) == {}


async def test_an_unremoved_address_never_reads_clean(world: _World) -> None:
    world.heads = {"a.md": _head(3, "A", live=True)}
    ch = _residue_client({"loom.documents": [{"source_uri": "a.md", "n": 3}]})
    left = await document_purge.residue(ORG, NS, ["a.md"], **_removed({"a.md": {"A"}}), ch=ch)
    assert left == {"loom.documents": 3}
    # purged whole, so its live head's own revision counts
    assert ch.statements("count() AS n FROM loom.documents")[0].params["revs"] == [4]
    assert ch.statements("FROM loom.knowledge_ingestions")[0].params["full"] == ["a.md"]


async def test_unfinished_mutations_names_every_purged_table() -> None:
    ch = RecordingCH().on("system.mutations", [{"n": 2}])
    assert await document_purge.unfinished_mutations(ch=ch) == 2
    tables = set(ch.calls[0].params["tables"])
    assert {"discussion_turns", "document_marks", "document_open_marks", "chunk_terms"} <= tables
    await document_purge.unfinished_mutations(postings=False, ch=ch)
    assert set(ch.calls[1].params["tables"]) == tables - {"chunk_terms"}


def test_the_postgres_floors_keep_what_the_locked_heads_hold() -> None:
    """Under the head lock: a live head keeps its revision and version, a deleted head at
    or above its floor was written since and keeps its own, a head where step 0 found
    none keeps everything; each ends its whole purge. A deleted head below its floor goes."""
    from server.knowledge.store.pg_documents import WHOLE, locked_floors

    uris = ["live.md", "since.md", "new.md", "gone.md"]
    floors = ([4, 4, WHOLE, 4], [104, 104, WHOLE, 104], [True, True, True, True])
    heads = [
        {"source_uri": "live.md", "revision": 3, "version": 103, "deleted": False},
        {"source_uri": "since.md", "revision": 5, "version": 105, "deleted": True},
        {"source_uri": "new.md", "revision": 1, "version": 900, "deleted": False},
        {"source_uri": "gone.md", "revision": 3, "version": 103, "deleted": True},
    ]
    revs, vers, whole = locked_floors(uris, floors, heads)
    assert revs == [3, 4, 0, 4]
    assert vers == [103, 104, 0, 104]
    assert whole == [False, False, False, True]
    assert floors[0] == [4, 4, WHOLE, 4]  # the caller's lists are left as they were


# The tables derived from one item: its links (with their end rows), the aliases it
# asserts, its facet values, its derivation record and the audit samples of its matches.
_LINK_TABLES = tuple(f"loom.{t}" for t in item_link_rows.TABLES)


def _linked(tmp_path: Path) -> KeptCH:
    return item_link_rows.kept(tmp_path)


async def _rows_of(kept: KeptCH, uri: str) -> dict[str, int]:
    """Per table, the rows `uri` owns, every version."""
    out = {}
    for table in _LINK_TABLES:
        owner = "source_uri" if "facet" in table or "derivation" in table else "owner_uri"
        [row] = await kept.query_all(
            f"SELECT count() AS n FROM {table} WHERE {owner} = {{u:String}}", {"u": uri}
        )
        out[table] = int(row["n"])
    return out


async def _seed_owned(kept: KeptCH, uri: str, *, revision: int) -> None:
    """One row of `uri` in each table: a link, an alias, a facet value, a derivation
    record and an audit sample, all at `revision`."""
    links = item_link_rows
    await links.insert(
        kept, "loom.item_links", [links.link(uri, "kb://b.md", ns=NS, revision=revision)]
    )
    await links.insert(kept, "loom.address_aliases", [links.alias(uri, f"{uri}.old", uri, ns=NS)])
    await links.insert(
        kept, "loom.document_facets", [links.facet(uri, "status", "open", ns=NS, revision=revision)]
    )
    await links.insert(
        kept, "loom.item_derivations", [links.derivation(uri, ns=NS, revision=revision)]
    )
    await links.insert(
        kept,
        "loom.link_audit_labels",
        [links.audit(f"s-{uri}", uri, ns=NS, owner_ns=NS, owner_revision=revision)],
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_whole_purge_leaves_no_row_the_item_owns(world: _World, tmp_path: Path) -> None:
    """Every table counts against the column naming the item that owns its rows: the
    residue finds each row before the purge, and after it none; a link of another item
    naming the purged address stays."""
    kept = _linked(tmp_path)
    await _seed_owned(kept, "a.md", revision=1)
    await item_link_rows.insert(
        kept, "loom.item_links", [item_link_rows.link("e.md", "a.md", ns=NS)]
    )
    world.heads = {"a.md": _head(1, "A", live=False)}
    removed = _removed({"a.md": {"A"}})

    left = await document_purge.residue_by_uri(
        ORG, NS, ["a.md"], **removed, ch=_residue_client({}, links=tmp_path)
    )
    assert left == {
        "a.md": {
            "loom.item_links": 1,
            "loom.item_link_ends": 2,
            "loom.address_aliases": 1,
            "loom.address_alias_owners": 1,
            "loom.document_facets": 1,
            "loom.document_facet_items": 1,
            "loom.item_derivations": 1,
            "loom.link_audit_labels": 1,
        }
    }
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], **removed, vectors="window", ch=_client(world, links=tmp_path)
    )
    assert set((await _rows_of(kept, "a.md")).values()) == {0}
    assert (await _rows_of(kept, "e.md"))["loom.item_link_ends"] == 2
    assert (
        await document_purge.residue_by_uri(
            ORG, NS, ["a.md"], **removed, ch=_residue_client({}, links=tmp_path)
        )
        == {}
    )


async def _seed_retracted(kept: KeptCH) -> None:
    """a.md at revision 3: a live link K1; a link K2, a `person:` link, an alias and a
    facet value each tombstoned at revision 3; a live facet value; its derivation record;
    an audit sample of revision 2 and one of revision 3."""
    links = item_link_rows
    person = "person:human:ana"
    await links.insert(
        kept,
        "loom.item_links",
        [
            links.link("a.md", "kb://k1.md", ns=NS, revision=2, version=1),
            links.link("a.md", "kb://k1.md", ns=NS, revision=3, version=2),
            links.link("a.md", "kb://k2.md", ns=NS, revision=2, version=1),
            links.link("a.md", "kb://k2.md", ns=NS, revision=3, version=2, removed=True),
            links.link("a.md", "kb://k3.md", ns=NS, asserter=person, version=1),
            links.link("a.md", "kb://k3.md", ns=NS, asserter=person, version=2, removed=True),
        ],
    )
    await links.insert(
        kept,
        "loom.address_aliases",
        [
            links.alias("a.md", "kb://old-a.md", "a.md", ns=NS, version=1),
            links.alias("a.md", "kb://old-a.md", "a.md", ns=NS, version=2, removed=True),
        ],
    )
    await links.insert(
        kept,
        "loom.document_facets",
        [
            links.facet("a.md", "priority", "high", ns=NS, revision=2, version=1),
            links.facet("a.md", "priority", "high", ns=NS, revision=3, version=2, removed=True),
            links.facet("a.md", "status", "open", ns=NS, revision=3, version=2),
        ],
    )
    await links.insert(kept, "loom.item_derivations", [links.derivation("a.md", ns=NS, revision=3)])
    await links.insert(
        kept,
        "loom.link_audit_labels",
        [
            links.audit("s2", "a.md", ns=NS, owner_ns=NS, owner_revision=2),
            links.audit("s3", "a.md", ns=NS, owner_ns=NS, owner_revision=3),
        ],
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_purge_below_a_head_drops_retracted_keys(world: _World, tmp_path: Path) -> None:
    kept = _linked(tmp_path)
    await _seed_retracted(kept)
    world.heads = {"a.md": _head(3, "A", live=True)}
    below = {"below_revision": {"a.md": 3}}
    left = await document_purge.residue_by_uri(
        ORG, NS, ["a.md"], **below, ch=_residue_client({}, links=tmp_path)
    )
    assert left == {
        "a.md": {
            "loom.item_links": 2,
            "loom.address_alias_owners": 1,
            "loom.document_facet_items": 1,
            "loom.link_audit_labels": 1,
        }
    }
    ch = _client(world, links=tmp_path)
    await document_purge.purge_documents(ORG, NS, ["a.md"], **below, vectors="window", ch=ch)

    assert await _rows_of(kept, "a.md") == {
        "loom.item_links": 2,  # K1, both versions
        "loom.item_link_ends": 4,
        "loom.address_aliases": 0,
        "loom.address_alias_owners": 0,
        "loom.document_facets": 1,  # status=open
        "loom.document_facet_items": 1,
        "loom.item_derivations": 1,
        "loom.link_audit_labels": 1,  # the sample of revision 3
    }
    read = [s.sql.split(" FROM ")[1].split(" ")[0] for s in ch.statements("max(version) AS top")]
    assert read == ["loom.item_links", "loom.address_alias_owners", "loom.document_facet_items"]
    order = [
        entry
        for entry in world.log
        if entry.startswith("DELETE FROM loom.") and _LINKED.search(entry)
    ]
    assert order == [
        "DELETE FROM loom.item_link_ends",
        "DELETE FROM loom.item_links",
        "DELETE FROM loom.address_aliases",
        "DELETE FROM loom.address_alias_owners",
        "DELETE FROM loom.document_facets",
        "DELETE FROM loom.document_facet_items",
        "DELETE FROM loom.link_audit_labels",
    ]
    assert (
        await document_purge.residue_by_uri(
            ORG, NS, ["a.md"], **below, ch=_residue_client({}, links=tmp_path)
        )
        == {}
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_each_retracted_key_is_bound_by_its_own_newest_version(
    world: _World, tmp_path: Path
) -> None:
    """K2's version written after the read, below K3's tombstone, stays; K3 goes."""
    kept = _linked(tmp_path)
    links = item_link_rows
    await links.insert(
        kept,
        "loom.item_links",
        [
            links.link("a.md", "kb://k2.md", ns=NS, version=1, removed=True),
            links.link("a.md", "kb://k3.md", ns=NS, version=10, removed=True),
        ],
    )
    world.heads = {"a.md": _head(3, "A", live=True)}
    again = links.insert_sql(
        "loom.item_links", [links.link("a.md", "kb://k2.md", ns=NS, version=5)]
    )

    def read_then_write(sql: str, params: dict[str, Any]) -> list[Any]:
        rows = clickhouse_local.run([], sql, params, path=tmp_path)
        if "FROM loom.item_links" in sql:
            clickhouse_local.run([again], "SELECT 1", path=tmp_path)
        return rows

    ch = _client(world, links=tmp_path, retracted=read_then_write)
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], below_revision={"a.md": 3}, vectors="window", ch=ch
    )
    left = await kept.query_all("SELECT to_address, version FROM loom.item_links")
    assert left == [{"to_address": "kb://k2.md", "version": 5}]
    assert await item_link_rows.count(kept, "loom.item_link_ends") == 2


async def test_a_purge_with_no_retracted_key_sends_no_delete(world: _World) -> None:
    world.heads = {"a.md": _head(3, "A", live=True)}
    ch = _client(world)
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], below_revision={"a.md": 3}, vectors="window", ch=ch
    )
    assert len(ch.statements("max(version) AS top")) == 3
    for table in ("item_links", "item_link_ends", "address_aliases", "document_facets"):
        assert not ch.statements(f"DELETE FROM loom.{table} ")


async def test_many_retracted_keys_are_cut_to_fit_each_field(world: _World) -> None:
    world.heads = {"a.md": _head(3, "A", live=True)}
    owner = "kb://docs/" + "a" * 60 + ".md"
    keys = [
        {
            "owner": owner,
            "k": [NS, owner, "stated:text", "mentions", 2**63 + i, 2**63 - i],
            "top": str(i),
        }
        for i in range(2_000)
    ]
    ch = _client(world, retracted=lambda sql, _p: keys if "FROM loom.item_links " in sql else [])
    await document_purge.purge_documents(
        ORG, NS, ["a.md"], below_revision={"a.md": 3}, vectors="window", ch=ch
    )
    ends = ch.statements("DELETE FROM loom.item_link_ends ")
    links = ch.statements("DELETE FROM loom.item_links ")
    assert len(ends) == len(links) > 1
    assert sum(len(s.params["keys"]) for s in links) == 2_000
    for s in ends + links:
        assert ch_params.fits(s.params["keys"]) and ch_params.fits(s.params["tops"])
        assert len(s.params["keys"]) == len(s.params["tops"])
    # the end rows are ordered by end_key: each delete binds its links' two address keys
    for s in ends:
        assert "end_key IN {ends:Array(UInt64)}" in s.sql
        bound = {end for *_, to_key, from_key in s.params["keys"] for end in (to_key, from_key)}
        assert s.params["ends"] == sorted(bound)
        assert ch_params.fits(s.params["ends"])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_record_counts_while_its_derive_is_behind(world: _World, tmp_path: Path) -> None:
    """At floor 3 the newest record decides: `current` at 3 counts 0 under an older
    `pending` at 3, while a newest `pending` at 3 or `current` at 2 counts 1."""
    kept = _linked(tmp_path)
    links = item_link_rows
    rows = [
        links.derivation("a.md", ns=NS, revision=2, version=1),
        links.derivation("a.md", ns=NS, revision=3, state="pending", version=2),
        links.derivation("a.md", ns=NS, revision=3, version=3),
        links.derivation("b.md", ns=NS, revision=2, version=1),
        links.derivation("b.md", ns=NS, revision=3, state="pending", version=2),
        links.derivation("c.md", ns=NS, revision=2, version=1),
    ]
    await links.insert(kept, "loom.item_derivations", rows)
    world.heads = {u: _head(3, u, live=True) for u in ("a.md", "b.md", "c.md")}
    left = await document_purge.residue_by_uri(
        ORG,
        NS,
        ["a.md", "b.md", "c.md"],
        below_revision=dict.fromkeys(("a.md", "b.md", "c.md"), 3),
        ch=_residue_client({}, links=tmp_path),
    )
    assert left == {
        "b.md": {"loom.item_derivations": 1},
        "c.md": {"loom.item_derivations": 1},
    }
