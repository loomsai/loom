"""Repository for the loom.chunks table family.

Knowledge ingestion writes one row per chunk into `loom.chunks`. Each
chunk inherits identity from its parent document (source_uri,
embedding_model). This module exposes the byte-level chunk operations;
the vector-search SQL lives in the search service.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby, pairwise
from typing import Any, TypedDict, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from server.core import rmt_carry
from server.core.ch import late_send, start_guard, write_limit_s
from server.core.ch_writes import mirrored_insert_settings
from server.core.hashing import sha256_document_text
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain import hidden_text
from server.knowledge.domain.chunk_metadata import read_structure
from server.knowledge.domain.chunking import Chunk, embedding_text
from server.knowledge.domain.discussion import loom_titled
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.live_chunks import (
    OF_REVISION_SQL,
    SUPERSESSIONS_TABLE,
    live_chunk_sql,
)
from server.knowledge.domain.section_value import is_noise
from server.knowledge.domain.sources import json_object
from server.knowledge.store import chunk_terms
from server.settings import settings

# Liveness for a statement of this module, which reads the one namespace it binds as
# `ns`; the second form is for a statement that also fixes the model it binds as `em`.
_LIVE_SQL = live_chunk_sql(namespace="ns")
_LIVE_OF_MODEL_SQL = live_chunk_sql(namespace="ns", model="em")


class ChunkRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    org: str
    namespace: str
    source_uri: str
    chunk_idx: int
    content: str
    tags: list[str] = []
    doc_metadata: str = "{}"
    chunk_metadata: str = "{}"
    ingested_at: datetime
    doc_superseded_at: datetime | None = None
    embedding_model: str
    embedding_dim: int = 0
    embedding: list[float] = []
    created_at: datetime
    embed_attempts: int = 0
    embed_last_error: str = ""
    embed_failed_at: datetime | None = None
    doc_version: int = 0
    # Why the original hid the chunk's text ('' none); 1 when default reads leave it out.
    hidden_reason: str = ""
    hidden: int = 0

    @property
    def revision(self) -> int:
        """The document revision the chunk was written as (0: none recorded)."""
        return read_structure(self.chunk_metadata).revision


class ChunkInsertRow(TypedDict):
    """One loom.chunks row as the ingest paths write it (`build_chunk_rows`)."""

    org: str
    namespace: str
    source_uri: str
    chunk_idx: int
    content: str
    context: str
    tags: list[str]
    doc_metadata: str
    chunk_metadata: str
    ingested_at: datetime
    doc_superseded_at: datetime | None
    doc_version: int
    embedding_model: str
    embedding_dim: int
    embedding: list[float]
    created_at: datetime
    content_sha256: str
    agent: str
    user_id: str
    session_id: str
    source_class: str
    keys: list[str]
    embed_input_sha256: str
    hidden_reason: str
    hidden_passage: str
    hidden: int


def build_chunk_rows(
    *,
    org: str,
    namespace: str,
    source_uri: str,
    title: str,
    chunks: Sequence[Chunk | StructuralChunk],
    contexts: Sequence[str],
    embeddings: Sequence[list[float]],
    tags: list[str],
    metadata: str,
    doc_version: int,
    revision: int,
    doc_format: str,
    embedding_model: str,
    embedding_dim: int,
    now: datetime,
    author: Mapping[str, str],
    hidden: Sequence[hidden_text.ChunkMark] | None = None,
) -> list[ChunkInsertRow]:
    """One ingestion's loom.chunks rows, every column set: each chunk with its
    context (`chunk_context`) and vector, the sha256 of the text the vector was
    computed from (`embedding_text`), the document's tags and metadata (JSON),
    its own section metadata with the document revision and format it is written
    as (what a search hit and a citation name), exact keys and content hash (what
    upsert's duplicate count and the dedup report match on), and the document's
    provenance (`author`: agent, user_id, session_id, source_class) that search
    returns and filters on. A noise section's `chunk_metadata` also carries its
    `section_value` label, judged by the sections alone for a document whose title Loom
    wrote (`discussion.loom_titled`). `hidden`: each chunk's hidden-text mark, aligned
    with `chunks` (None: every chunk visible)."""
    marks = hidden if hidden is not None else [hidden_text.VISIBLE] * len(chunks)
    labels = _noise_labels(title, chunks, loom_titled=loom_titled(json_object(metadata)))
    return [
        {
            "org": org,
            "namespace": namespace,
            "source_uri": source_uri,
            "chunk_idx": chunk.idx,
            "content": chunk.text,
            "context": context,
            "tags": tags,
            "doc_metadata": metadata,
            "chunk_metadata": json.dumps(
                {**chunk.meta, "revision": revision, "format": doc_format, **label},
                sort_keys=True,
            ),
            "ingested_at": now,
            "doc_superseded_at": None,
            "doc_version": doc_version,
            "embedding_model": embedding_model,
            "embedding_dim": embedding_dim,
            "embedding": embedding,
            "created_at": now,
            "content_sha256": sha256_document_text(chunk.text),
            "agent": author["agent"],
            "user_id": author["user_id"],
            "session_id": author["session_id"],
            "source_class": author["source_class"],
            "keys": list(chunk.keys),
            "embed_input_sha256": hashlib.sha256(
                embedding_text(context, chunk.text).encode()
            ).hexdigest(),
            "hidden_reason": mark.reason,
            "hidden_passage": mark.passage,
            "hidden": mark.hidden,
        }
        for chunk, context, embedding, label, mark in zip(
            chunks, contexts, embeddings, labels, marks, strict=True
        )
    ]


def _noise_labels(
    title: str, chunks: Sequence[Chunk | StructuralChunk], *, loom_titled: bool
) -> list[dict[str, object]]:
    """Per chunk, the `chunk_metadata` fields that label a noise section; none for
    content. A section is judged whole: the windows of one section share its verdict,
    read as the section's text once (`_section_text`)."""
    out: list[dict[str, object]] = []
    for _, run in groupby(chunks, key=_section_key):
        part = list(run)
        noise = is_noise(title, part[0].section_path, _section_text(part), loom_titled=loom_titled)
        label: dict[str, object] = {"noise": True} if noise else {}
        out += [label] * len(part)
    return out


def _section_key(chunk: Chunk | StructuralChunk) -> tuple[tuple[str, ...], int]:
    # Text chunks of a repeated heading differ by their section index; an extracted
    # file's adjacent repeated headings share one verdict, read as one text.
    return chunk.section_path, chunk.section_idx if isinstance(chunk, Chunk) else 0


def _section_text(part: list[Chunk | StructuralChunk]) -> str:
    """The text of one section's windows: a text window continues the one before it
    (`window` cuts slices of the document, overlapping or touching), with the part they
    share left out; a file's packed blocks are joined whole, one per line."""
    text = part[0].text
    for prev, cur in pairwise(part):
        overlap = -1
        if isinstance(prev, Chunk) and isinstance(cur, Chunk) and prev.char_start < cur.char_start:
            overlap = prev.char_start + len(prev.text) - cur.char_start
        text += cur.text[overlap:] if overlap >= 0 else "\n" + cur.text
    return text


class DocDuplicateCluster(TypedDict):
    content_sha256: str
    doc_count: int
    # (doc_id, source_uri, title, ingested_at) per document, at most 50
    docs: list[tuple[UUID, str, str, datetime]]


class ChunkDuplicateCluster(TypedDict):
    content_sha256: str
    chunk_count: int
    uri_count: int
    # (source_uri, chunk_idx) per chunk, at most 20
    samples: list[tuple[str, int]]


class DocHashMatch(TypedDict):
    source_uri: str
    doc_id: UUID
    title: str
    ingested_at: datetime


def _hydrate(row: dict[str, Any]) -> ChunkRow:
    return ChunkRow(
        org=row["org"],
        namespace=row["namespace"],
        source_uri=row["source_uri"],
        chunk_idx=int(row["chunk_idx"]),
        content=row["content"],
        tags=list(row.get("tags") or []),
        doc_metadata=row.get("doc_metadata") or "{}",
        chunk_metadata=row.get("chunk_metadata") or "{}",
        ingested_at=row["ingested_at"],
        doc_superseded_at=row.get("doc_superseded_at"),
        embedding_model=row["embedding_model"],
        embedding_dim=int(row.get("embedding_dim", 0) or 0),
        embedding=list(row.get("embedding") or []),
        created_at=row["created_at"],
        embed_attempts=int(row.get("embed_attempts", 0) or 0),
        embed_last_error=row.get("embed_last_error", "") or "",
        embed_failed_at=row.get("embed_failed_at"),
        doc_version=int(row.get("doc_version", 0) or 0),
        hidden_reason=str(row.get("hidden_reason") or ""),
        hidden=int(row.get("hidden") or 0),
    )


async def list_for_doc(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    embedding_model: str,
    ch: _CHClient | None = None,
) -> list[ChunkRow]:
    """All active (non-superseded) chunks for one document, ordered by chunk_idx, hidden
    ones included: each reader filters by `hidden`."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT org, namespace, source_uri, chunk_idx, content, tags,
               doc_metadata, chunk_metadata, ingested_at, doc_superseded_at,
               embedding_model, embedding_dim, embedding, created_at,
               embed_attempts, embed_last_error, embed_failed_at, doc_version,
               toString(hidden_reason) AS hidden_reason, hidden
        FROM loom.chunks
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND embedding_model = {em:String}
          AND source_uri = {uri:String}
          AND """
        + _LIVE_OF_MODEL_SQL
        + """
        ORDER BY chunk_idx ASC
        """,
        params={
            "org": org,
            "ns": namespace,
            "em": embedding_model,
            "uri": source_uri,
        },
    )
    return [_hydrate(r) for r in rows]


async def mark_doc_superseded(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    embedding_model: str | None = None,
    before_version: int | None = None,
    only_version: int | None = None,
    when: datetime | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Mark every chunk of a document as superseded, or with `before_version`
    every chunk of an older ingestion (a publish retires what it replaced), or
    with `only_version` the chunks of one ingestion (a publish that stopped
    before its document row).

    Omit `embedding_model` to supersede across every embedding model for
    this doc (the knowledge.delete wire semantics). `when` defaults to
    CH's now().
    """
    ch = ch or _default_client()
    where = ["source_uri = {uri:String}"]
    params: dict[str, Any] = {"org": org, "ns": namespace, "uri": source_uri}
    if before_version is not None:
        where.append("doc_version < {before:UInt64}")
        params["before"] = before_version
    if only_version is not None:
        where.append("doc_version = {only:UInt64}")
        params["only"] = only_version
    if embedding_model is not None:
        where.append("embedding_model = {em:String}")
        params["em"] = embedding_model
    await _record_supersessions(ch, where, params, when)


async def _record_supersessions(
    ch: _CHClient,
    where: list[str],
    params: dict[str, Any],
    when: datetime | None,
) -> None:
    """Retire every live ingestion matching `where` by listing it in
    loom.chunk_supersessions — one row per (model, uri, doc_version) —
    instead of a lightweight UPDATE of loom.chunks, which leaves a patch part
    (cleared only once the base parts it covers merge away) that turns the
    codes-first vector read off (ClickHouse issue #119885). An ingestion
    written after this statement carries a newer doc_version and stays live,
    even in the same second. `params` must carry `org` and `ns`.

    Sent under a publication's lease (`pg_lease.leased`), it starts by the lease's end
    and runs no longer than the write limit, as the lease's inserts do
    (`rmt_carry.send_deadline`, `ch.write_limit_s`), so an erasure or a restore that
    waited the lease out (`pg.insert_bound_s`) finds no retirement landing after it. Its
    deadline is drawn once: the client's reconnect retry keeps it, so one that would
    start later is refused as a late send even while the lease has time left."""
    if when is not None:
        at_sql = "{when:DateTime}"
        params = {**params, "when": when}
    else:
        at_sql = "now()"
    guard, limit = "", None
    if rmt_carry.sent_under_lease():
        deadline = await rmt_carry.measured_send_deadline(ch)
        params = {**params, "send_by_ms": round(deadline * 1000)}
        guard = f" AND {start_guard('{send_by_ms:Int64}')}"
        limit = {"max_execution_time": write_limit_s()}
    try:
        await ch.execute(
            f"""
            INSERT INTO {SUPERSESSIONS_TABLE}
                (org, namespace, embedding_model, source_uri, doc_version, superseded_at)
            SELECT DISTINCT org, namespace, embedding_model, source_uri, doc_version, {at_sql}
            FROM loom.chunks
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND {" AND ".join(where)}
              AND {_LIVE_SQL}{guard}
            """,
            params=params,
            settings=limit,
        )
    except Exception as e:
        late = late_send(e, "a chunk retirement")
        if late is not None:
            raise late from None  # a fresh send, under a fresh lease, may go
        raise


async def count_active_for_doc(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Count non-superseded chunks for one document."""
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT count() AS n
        FROM loom.chunks
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND source_uri = {uri:String}
          AND """
        + _LIVE_SQL
        + """
        """,
        params={"org": org, "ns": namespace, "uri": source_uri},
    )
    return int(row["n"]) if row else 0


# `chunk_metadata` with its `revision` set to `{to_rev:UInt64}`, its other keys kept. Every
# reader parses it (`read_structure`), so the key order and spacing need not match
# `build_chunk_rows`.
_WITH_REVISION_SQL = (
    "jsonMergePatch(if(chunk_metadata = '', '{}', chunk_metadata),"
    " concat('{\"revision\":', toString({to_rev:UInt64}), '}'))"
)


async def embedding_models(
    org: str, namespace: str, source_uri: str, *, ch: _CHClient | None = None
) -> list[str]:
    """The embedding models the source's chunks are stored under, live or not."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT DISTINCT embedding_model AS m FROM loom.chunks WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String} LIMIT 100",
        params={"org": org, "ns": namespace, "uri": source_uri},
    )
    return [str(r["m"]) for r in rows]


# The live chunks of a source's revision `{rev:UInt64}`, of any version up to
# `{v:UInt64}`: what a document row at that version serves.
SERVED_SQL = f"doc_version <= {{v:UInt64}} AND {OF_REVISION_SQL} AND {_LIVE_SQL}"


async def count_revision(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    ch: _CHClient | None = None,
) -> int:
    """The live chunks of the source's `revision` of any version up to `upto_version`:
    those `copy_revision` copies, counted alike."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.chunks WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String}"
        f" AND {SERVED_SQL}",
        params={"org": org, "ns": namespace, "uri": source_uri, "rev": revision, "v": upto_version},
    )
    return int(row["n"]) if row else 0


async def first_written_s(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    ch: _CHClient | None = None,
) -> int | None:
    """The earliest `created_at` (Unix seconds) of the chunks `count_revision` counts;
    None when there is none."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT count() AS n, toUnixTimestamp(min(created_at)) AS s FROM loom.chunks"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        f" AND {SERVED_SQL}",
        params={"org": org, "ns": namespace, "uri": source_uri, "rev": revision, "v": upto_version},
    )
    return int(row["s"]) if row and int(row["n"]) else None


@dataclass(frozen=True)
class RevisionChunk:
    """A served chunk's hidden-text columns, and its text when asked for."""

    chunk_idx: int
    reason: str
    passage: str
    hidden: int
    content: str = ""


@dataclass(frozen=True)
class ChunkFlags:
    """The hidden-text columns a re-flagged copy writes: one entry per `chunk_idx`."""

    idx: tuple[int, ...]
    reason: tuple[str, ...]
    passage: tuple[str, ...]
    hidden: tuple[int, ...]


async def revision_chunks(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    content: bool,
    ch: _CHClient | None = None,
) -> list[RevisionChunk]:
    """The chunks `copy_revision` copies, one per `chunk_idx` in order (of two live
    ingestions of the revision, the newer), with their text when `content` is set."""
    ch = ch or _default_client()
    text = ", content" if content else ""
    rows = await ch.query_all(
        "SELECT chunk_idx, toString(hidden_reason) AS reason, hidden_passage AS passage,"
        f" hidden{text} FROM loom.chunks WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        f" AND source_uri = {{uri:String}} AND {SERVED_SQL}"
        " ORDER BY chunk_idx, doc_version DESC LIMIT 1 BY chunk_idx LIMIT {cap:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "rev": revision,
            "v": upto_version,
            "cap": settings.knowledge_ingest_max_chunks + 1,
        },
    )
    return [
        RevisionChunk(
            int(r["chunk_idx"]),
            str(r["reason"]),
            str(r["passage"]),
            int(r["hidden"]),
            str(r.get("content", "")),
        )
        for r in rows
    ]


# A re-flagged copy's hidden-text columns, read from the flag arrays by `chunk_idx`; a
# chunk the arrays do not name is written hidden (fail closed).
_FLAGGED_SQL = (
    ", if(indexOf({f_idx:Array(UInt32)}, chunk_idx) = 0, '',"
    " {f_reason:Array(String)}[indexOf({f_idx:Array(UInt32)}, chunk_idx)]) AS hidden_reason,"
    " if(indexOf({f_idx:Array(UInt32)}, chunk_idx) = 0, '',"
    " {f_passage:Array(String)}[indexOf({f_idx:Array(UInt32)}, chunk_idx)]) AS hidden_passage,"
    " if(indexOf({f_idx:Array(UInt32)}, chunk_idx) = 0, toUInt8(1),"
    " {f_hidden:Array(UInt8)}[indexOf({f_idx:Array(UInt32)}, chunk_idx)]) AS hidden"
)


async def copy_revision(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    to_namespace: str,
    to_version: int,
    to_revision: int,
    stamp: tuple[int, int, int],
    flags: ChunkFlags | None = None,
    ch: _CHClient | None = None,
) -> bool:
    """Copy the live chunks of the source's `revision`, of any version up to
    `upto_version` (a metadata edit writes a new row version and leaves the chunks at
    theirs), into `to_namespace` at `to_version` and `to_revision`, every column and
    vector with them, inside ClickHouse: a moved document's chunks, or a revision's
    chunks re-flagged in place with `flags`. Whether every one landed."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "uri": source_uri,
        "rev": revision,
        "v": upto_version,
        "to_ns": to_namespace,
        "to_v": to_version,
        "to_rev": to_revision,
        "rd": stamp[0],
        "ord": stamp[1],
        "wd": stamp[2],
    }
    if flags is not None:
        params |= {
            "f_idx": list(flags.idx),
            "f_reason": list(flags.reason),
            "f_passage": list(flags.passage),
            "f_hidden": list(flags.hidden),
        }
    picked = f"namespace = {{ns:String}} AND {SERVED_SQL}"
    # The rows are picked in an inner query: an outer WHERE would read the replaced
    # columns, not the stored ones. `SELECT *` keeps a column a newer build added.
    # `created_at` is when they were written there: what the erasure ledger is read
    # against for a later move of them. `stamp` is the target's retention stamps
    # (`retention_days`, `org_retention_days`, `warm_days`), never the source's.
    # The copies' postings are written by the view (`mirrored_insert_settings`).
    await ch.execute(
        "INSERT INTO loom.chunks SELECT * REPLACE ({to_ns:String} AS namespace,"
        f" {{to_v:UInt64}} AS doc_version, {_WITH_REVISION_SQL} AS chunk_metadata,"
        " now() AS created_at, {rd:UInt16} AS retention_days,"
        " {ord:UInt16} AS org_retention_days, {wd:UInt16} AS warm_days"
        f"{_FLAGGED_SQL if flags is not None else ''})"
        " FROM (SELECT * FROM loom.chunks WHERE org = {org:String}"
        f" AND source_uri = {{uri:String}} AND {picked})",
        params=params,
        settings=mirrored_insert_settings(),
    )
    # Counted by version too, so a copy into its own namespace is not counted twice.
    row = await ch.query_one(
        "SELECT countIf(namespace = {ns:String} AND doc_version <= {v:UInt64}) AS here,"
        " countIf(namespace = {to_ns:String} AND doc_version = {to_v:UInt64}) AS there"
        " FROM loom.chunks"
        " WHERE org = {org:String} AND namespace IN ({ns:String}, {to_ns:String})"
        f" AND source_uri = {{uri:String}} AND (({picked})"
        " OR (namespace = {to_ns:String} AND doc_version = {to_v:UInt64}))",
        params=params,
    )
    return row is not None and int(row["here"]) == int(row["there"])


async def count_version(
    org: str, namespace: str, source_uri: str, doc_version: int, *, ch: _CHClient | None = None
) -> int:
    """Live chunks of one ingestion of a document (`doc_version`)."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
        f" AND source_uri = {{uri:String}} AND doc_version = {{v:UInt64}} AND {_LIVE_SQL}",
        params={"org": org, "ns": namespace, "uri": source_uri, "v": doc_version},
    )
    return int(row["n"]) if row else 0


async def count_active_by_uri(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    before_version: int | None = None,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Per-uri active chunk counts in one CH query, with `before_version` only those of
    older versions.

    URIs with no active chunks are omitted from the result — callers
    should default-zero on miss.
    """
    if not source_uris:
        return {}
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "uris": source_uris}
    older = ""
    if before_version is not None:
        older = " AND doc_version < {before:UInt64}"
        params["before"] = before_version
    rows = await ch.query_all(
        """
        SELECT source_uri, count() AS n
        FROM loom.chunks
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND source_uri IN {uris:Array(String)}
          AND """
        + _LIVE_SQL
        + older
        + """
        GROUP BY source_uri
        """,
        params=params,
    )
    return {r["source_uri"]: int(r["n"]) for r in rows}


async def live_versions_by_uri(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    embedding_model: str,
    ch: _CHClient | None = None,
) -> dict[str, set[int]]:
    """The versions of each source that hold live chunks under `embedding_model`, in one
    query; a source with none is absent."""
    if not source_uris:
        return {}
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT source_uri, groupUniqArray(doc_version) AS versions FROM loom.chunks"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri IN {uris:Array(String)} AND embedding_model = {em:String}"
        f" AND {_LIVE_OF_MODEL_SQL} GROUP BY source_uri LIMIT {{n:UInt32}}",
        params={
            "org": org,
            "ns": namespace,
            "uris": source_uris,
            "em": embedding_model,
            "n": len(source_uris),
        },
    )
    return {str(r["source_uri"]): {int(v) for v in r["versions"]} for r in rows}


async def delete_versions(
    org: str,
    namespace: str,
    versions: Sequence[tuple[str, int]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the chunk rows of these (source, version) pairs: a write's own chunks of a
    document an erasure removed since it was read, so its text and author do not outlive
    the erasure as retired rows. Their postings follow them (`chunk_terms.delete_versions`)."""
    if not versions:
        return
    ch = ch or _default_client()
    await ch.execute(
        "DELETE FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
        "AND (source_uri, doc_version) IN {rows:Array(Tuple(String, UInt64))} "
        "SETTINGS lightweight_deletes_sync = 2",
        params={"org": org, "ns": namespace, "rows": [(u, int(v)) for u, v in versions]},
    )
    await chunk_terms.delete_versions(org, namespace, versions, ch=ch)


async def retire_versions(
    org: str,
    namespace: str,
    versions: Sequence[tuple[str, int]],
    *,
    embedding_models: Sequence[str],
    when: datetime,
    ch: _CHClient | None = None,
) -> None:
    """Retire these (source, version) pairs' chunks under each of `embedding_models`, in
    one statement: a write's own chunks of versions it did not publish, or a moved copy
    taken back. The supersession rows are written from the pairs, not read off
    loom.chunks, so they also retire rows of an insert that timed out and lands after
    them."""
    if not versions or not embedding_models:
        return
    ch = ch or _default_client()
    await ch.insert(
        SUPERSESSIONS_TABLE,
        [  # supersession rows, not chunk rows (which `build_chunk_rows` alone writes)
            dict(
                org=org,
                namespace=namespace,
                embedding_model=model,
                source_uri=uri,
                doc_version=int(version),
                superseded_at=when,
            )
            for model in embedding_models
            for uri, version in versions
        ],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def mark_docs_superseded(
    org: str,
    namespace: str,
    before: Mapping[str, int],
    *,
    when: datetime | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Bulk variant of `mark_doc_superseded(before_version=...)`: for each source in
    `before`, retire its chunk versions older than `before[source_uri]`, in one
    statement."""
    if not before:
        return
    ch = ch or _default_client()
    uris = sorted(before)
    await _record_supersessions(
        ch,
        [
            "source_uri IN {uris:Array(String)}",
            "doc_version < arrayElement({befores:Array(UInt64)},"
            " indexOf({uris:Array(String)}, source_uri))",
        ],
        {"org": org, "ns": namespace, "uris": uris, "befores": [int(before[u]) for u in uris]},
        when,
    )


def _excluded(exclude: Callable[[dict[str, Any]], str] | None, params: dict[str, Any]) -> str:
    """` AND <term>` for the rows a scan leaves out, its values set in `params`; ''
    when it leaves out none."""
    term = exclude(params) if exclude is not None else ""
    return f" AND {term}" if term else ""


async def find_doc_duplicate_clusters(
    org: str,
    namespace: str,
    *,
    limit: int = 50,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[DocDuplicateCluster]:
    """List live docs grouped by `content_sha256` where the cluster
    has more than one distinct `source_uri`. Excludes empty hashes.
    Ordered by cluster size desc. `exclude` sets its values in the statement's
    parameters and returns a term over `namespace` and `source_uri` for the rows the
    scan leaves out; '' leaves out none.
    """
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    rows = await ch.query_all(
        f"""
        SELECT
            content_sha256,
            count() AS doc_count,
            groupArray(50)((doc_id, source_uri, title, ingested_at)) AS docs
        FROM loom.documents FINAL
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND superseded_at IS NULL
          AND content_sha256 != ''{_excluded(exclude, params)}
        GROUP BY content_sha256
        HAVING uniqExact(source_uri) > 1
        ORDER BY doc_count DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return cast(list[DocDuplicateCluster], rows)


async def find_chunk_duplicate_clusters(
    org: str,
    namespace: str,
    *,
    limit: int = 50,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[ChunkDuplicateCluster]:
    """List chunks grouped by `content_sha256` where the cluster spans
    more than one `source_uri` — the boilerplate-overlap signal. Higher
    cardinality than doc clustering, so callers opt in. `exclude` is
    `find_doc_duplicate_clusters`'s.
    """
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    rows = await ch.query_all(
        """
        SELECT
            content_sha256,
            count() AS chunk_count,
            uniqExact(source_uri) AS uri_count,
            groupArray(20)((source_uri, chunk_idx)) AS samples
        FROM loom.chunks
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND """
        + _LIVE_SQL
        + """
          AND content_sha256 != ''"""
        + _excluded(exclude, params)
        + """
        GROUP BY content_sha256
        HAVING uri_count > 1
        ORDER BY chunk_count DESC
        LIMIT {lim:UInt32}
        """,
        params=params,
    )
    return cast(list[ChunkDuplicateCluster], rows)


async def find_doc_by_content_sha256(
    org: str,
    namespace: str,
    content_sha256: str,
    *,
    excluding_source_uri: str = "",
    ch: _CHClient | None = None,
) -> DocHashMatch | None:
    """Find a live document matching this content hash under a
    *different* source_uri (cross-URI duplication detection).

    Excludes the current upsert's own source_uri (no self-match) and
    empty `content_sha256` (a row without a hash must not match a non-empty
    hash). Returns first match by ingested_at DESC, or None.
    """
    if not content_sha256:
        return None
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT source_uri, doc_id, title, ingested_at
        FROM loom.documents FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND content_sha256 = {sha:String}
          AND content_sha256 != ''
          AND source_uri != {ex:String}
          AND superseded_at IS NULL
        ORDER BY ingested_at DESC
        LIMIT 1
        """,
        params={
            "org": org,
            "ns": namespace,
            "sha": content_sha256,
            "ex": excluding_source_uri,
        },
    )
    return cast(DocHashMatch | None, row)


async def count_matching_chunk_hashes(
    org: str,
    namespace: str,
    chunk_hashes: list[str],
    *,
    excluding_source_uri: str = "",
    ch: _CHClient | None = None,
) -> int:
    """Count live chunks whose `content_sha256` is in `chunk_hashes` and
    that live under a *different* source_uri than the current upsert —
    the boilerplate-overlap signal. Pure metadata; storage stays
    per-document.
    """
    non_empty = [h for h in chunk_hashes if h]
    if not non_empty:
        return 0
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT count() AS n
        FROM loom.chunks
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND content_sha256 IN {hashes:Array(String)}
          AND source_uri != {ex:String}
          AND """
        + _LIVE_SQL
        + """
        """,
        params={
            "org": org,
            "ns": namespace,
            "hashes": non_empty,
            "ex": excluding_source_uri,
        },
    )
    return int(row["n"]) if row else 0


async def insert_chunks(
    rows: list[ChunkInsertRow],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Bulk insert, committed before it returns, so chunks are immediately visible to
    the next search. The view `loom.chunk_terms_mv` writes each chunk's postings inside
    the insert, so it is sent with `mirrored_insert_settings`: a retry of the batch is
    dropped on loom.chunks and still completes a view write that failed.
    """
    ch = ch or _default_client()
    if not rows:
        return 0
    await ch.insert(
        "loom.chunks",
        cast(list[dict[str, Any]], rows),
        settings=mirrored_insert_settings(),
    )
    return len(rows)


async def vectors_by_input(
    org: str,
    namespace: str,
    embedding_model: str,
    embedding_dim: int,
    input_shas: list[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, list[float]]:
    """The stored vector of each embedding input (by its sha256) this namespace
    already embedded under `embedding_model`, live or not: the same text under
    the same model is the same vector, and no namespace reuses another's."""
    if not input_shas:
        return {}
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT embed_input_sha256 AS sha, any(embedding) AS vector FROM loom.chunks"
        " WHERE org = {org:String} AND namespace = {ns:String} AND embedding_model = {em:String}"
        " AND embed_input_sha256 IN {shas:Array(String)} AND embedding_dim = {dim:UInt16}"
        " AND length(embedding) = {dim:UInt16}"
        " GROUP BY embed_input_sha256",
        params={
            "org": org,
            "ns": namespace,
            "em": embedding_model,
            "dim": embedding_dim,
            "shas": input_shas,
        },
    )
    return {str(r["sha"]): [float(x) for x in r["vector"]] for r in rows}
