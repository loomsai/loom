"""The statements of a document read at a past record time, and of a document's list of
ingestions.

`loom.chunks` keeps the chunks of every published ingestion and
`loom.chunk_supersessions` records when each was retired, so the passages a namespace
served at a record time are read with `live_chunk_at_sql`. A restore removes the
retirement rows of the delete it undoes; its row in `loom.audit_log` holds the delete's
time and the version the restore wrote, and `restores_after` reads those rows.

No statement here reads a chunk an erasure stamped (`doc_superseded_at`).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.live_chunks import SUPERSESSIONS_TABLE, live_chunk_at_sql
from server.knowledge.store import lexical

_NS = "org = {org:String} AND namespace = {ns:String}"
_DOC = f"{_NS} AND source_uri = {{uri:String}}"
# Live at the stamp asked, under any embedding model: the chunks of the one document
# bound as `uri`, and those of the documents bound as `uris`.
_LIVE_AT_DOC = live_chunk_at_sql(namespace="ns", source_uri="uri")
_LIVE_AT_DOCS = live_chunk_at_sql(namespace="ns", source_uris="uris")
_REVISION = "JSONExtractUInt(chunk_metadata, 'revision')"
_PASSAGE = (
    "chunk_idx, content, chunk_metadata, doc_version, ingested_at, user_id, "
    "toString(hidden_reason) AS hidden_reason, hidden"
)

# The most restore records one read of the past takes; one more means cut.
RESTORES_BOUND = 10_000  # not a setting: a bound on one read's rows, flagged when reached
# The most ingestions under another embedding model one search judges; one more means cut.
UNREAD_BOUND = 256  # not a setting: a bound on one read's rows, flagged when reached
# The ingestions under another model judged in one step; a kept one ends the judging.
UNREAD_STEP = 32  # not a setting: bounds the fence reads of one step
# The most ingestions of one document a report lists.
REVISIONS_LISTED = 50  # not a setting: a bound on one report's rows, flagged when reached


async def restores_after(
    org: str, namespace: str, k: int, k_s: datetime, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The restores recorded at or after the second `k_s`, one row a document: `absent`
    when one of them undid a delete made by `k_s` with a version written after the stamp
    `k`, so the document was deleted at `k`; `in_second` when that delete was made in
    the second `k_s` itself, where the restore left no retirement row to count;
    `unrecorded` when one names no delete time and is no refusal, as a build that keeps
    none writes it. `records` is the number of rows read, the same on every row; above
    `RESTORES_BOUND` the read was cut. The table is ordered by
    (org, namespace, event_type, ts)."""
    return await (ch or _default_client()).query_all(
        """
        SELECT JSONExtractString(subject, 'source_uri') AS source_uri,
               max(JSONHas(subject, 'deleted_at')
                   AND parseDateTimeBestEffortOrZero(JSONExtractString(subject, 'deleted_at'))
                       <= {k_s:DateTime}
                   AND JSONExtractUInt(subject, 'restored_version') > {k:UInt64}) AS absent,
               max(JSONHas(subject, 'deleted_at')
                   AND parseDateTimeBestEffortOrZero(JSONExtractString(subject, 'deleted_at'))
                       = {k_s:DateTime}
                   AND JSONExtractUInt(subject, 'restored_version') > {k:UInt64}) AS in_second,
               max(NOT JSONHas(subject, 'deleted_at')
                   AND NOT (JSONHas(subject, 'restored')
                            AND NOT JSONExtractBool(subject, 'restored'))) AS unrecorded,
               sum(count()) OVER () AS records
        FROM (
            SELECT subject FROM loom.audit_log
            WHERE org = {org:String} AND namespace = {ns:String}
              AND event_type = 'knowledge.restore' AND ts >= {k_s:DateTime}
            ORDER BY ts
            LIMIT {cap:UInt32}
        )
        GROUP BY source_uri
        """,
        params={"org": org, "ns": namespace, "k": k, "k_s": k_s, "cap": RESTORES_BOUND + 1},
    )


async def passages_at(
    org: str,
    namespace: str,
    model: str,
    source_uri: str,
    k: int,
    k_s: datetime,
    *,
    newest_only: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The document's chunks that were live at the stamp `k`, in document order. Each
    ingestion live then is read once: under `model` when it has chunks of it, else under
    the model whose name sorts last, so one written under another embedding model is not
    left out. Two ingestions live then are both returned: a read at a past time under
    the ClickHouse authority serves every ingestion live then. `newest_only` returns the
    newest alone, as the Postgres authority serves a document's current ingestion alone."""
    newest = " AND doc_version = newest" if newest_only else ""
    return await (ch or _default_client()).query_all(
        f"""
        SELECT {_PASSAGE} FROM (
            SELECT {_PASSAGE},
                   embedding_model = argMax(
                       embedding_model, (embedding_model = {{em:String}}, embedding_model)
                   ) OVER (PARTITION BY doc_version) AS served,
                   max(doc_version) OVER () AS newest
            FROM loom.chunks WHERE {_DOC} AND {_LIVE_AT_DOC}
        )
        WHERE served{newest}
        ORDER BY chunk_idx, doc_version
        """,
        params={"org": org, "ns": namespace, "em": model, "uri": source_uri, "k": k, "k_s": k_s},
    )


async def passages_of_revision(
    org: str,
    namespace: str,
    model: str,
    source_uri: str,
    revision: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The chunks of the document's newest ingestion that records `revision`, retired or
    not, in document order: under `model` when that ingestion has chunks of it, else
    under the model it has."""
    of_revision = f"{_DOC} AND doc_superseded_at IS NULL AND {_REVISION} = {{rev:UInt64}}"
    return await (ch or _default_client()).query_all(
        f"""
        SELECT {_PASSAGE} FROM loom.chunks
        WHERE {of_revision}
          AND (doc_version, toString(embedding_model)) IN (
              SELECT max(doc_version),
                     argMax(toString(embedding_model),
                            (doc_version, embedding_model = {{em:String}}))
              FROM loom.chunks WHERE {of_revision}
              HAVING count() > 0
          )
        ORDER BY chunk_idx
        """,
        params={"org": org, "ns": namespace, "uri": source_uri, "rev": revision, "em": model},
    )


async def passages_named(
    org: str,
    namespace: str,
    passages: list[tuple[str, int, int]],
    wholes: list[tuple[str, int]],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The chunks named by `passages`, each a (source_uri, doc_version, chunk_idx), one
    row a chunk under whichever embedding model holds it, with its text; and for each
    ingestion of `wholes`, a (source_uri, doc_version), its first chunk without text,
    which says the ingestion is stored. Retired ingestions are read; a chunk an erasure
    stamped is not. A hidden chunk's text is '': no agent read serves it. The inner flag
    has a name of its own: an outer alias of its name would stand for the aggregate
    inside the other aggregate."""
    if not passages and not wholes:
        return []
    return await (ch or _default_client()).query_all(
        f"""
        SELECT source_uri, doc_version, chunk_idx,
               argMax(if(asked AND hidden = 0, content, ''), embedding_model) AS content,
               max(asked) AS named, any(user_id) AS user_id, min(ingested_at) AS ingested_at
        FROM (
            SELECT source_uri, doc_version, chunk_idx, content, hidden, embedding_model,
                   user_id, ingested_at,
                   (source_uri, doc_version, chunk_idx)
                       IN {{passages:Array(Tuple(String, UInt64, UInt32))}} AS asked
            FROM loom.chunks
            WHERE {_NS} AND doc_superseded_at IS NULL
              AND source_uri IN {{uris:Array(String)}}
              AND (asked OR (chunk_idx = 0
                             AND (source_uri, doc_version)
                                 IN {{wholes:Array(Tuple(String, UInt64))}}))
        )
        GROUP BY source_uri, doc_version, chunk_idx
        ORDER BY source_uri, doc_version, chunk_idx
        """,
        params={
            "org": org,
            "ns": namespace,
            "passages": passages,
            "wholes": wholes,
            "uris": sorted({uri for uri, *_ in [*passages, *wholes]}),
        },
    )


async def ingestions_at(
    org: str,
    namespace: str,
    model: str,
    source_uris: list[str],
    k: int,
    k_s: datetime,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The ingestions of these documents that were live at the stamp `k`, under any
    embedding model: each one's stamp, the user it was written for, the oldest write
    time of its chunks, `newest`, the newest such stamp of its document, and
    `read_by_legs`, whether a chunk of it live then is embedded under `model`, the one a
    search's legs read (a move copies a document's live chunks under every model to one
    stamp). The flag applies no request filter: an ingestion with a chunk under `model`
    is read under `model` alone, as `passages_at` reads it."""
    if not source_uris:
        return []
    return await (ch or _default_client()).query_all(
        f"""
        SELECT source_uri, doc_version, any(user_id) AS user_id,
               min(ingested_at) AS ingested_at,
               max(doc_version) OVER (PARTITION BY source_uri) AS newest,
               countIf(embedding_model = {{em:String}} AND embedding_dim > 0) > 0
                   AS read_by_legs
        FROM loom.chunks
        WHERE {_NS} AND source_uri IN {{uris:Array(String)}} AND {_LIVE_AT_DOCS}
        GROUP BY source_uri, doc_version
        """,
        params={
            "org": org,
            "ns": namespace,
            "em": model,
            "uris": source_uris,
            "k": k,
            "k_s": k_s,
        },
    )


async def retirements(
    org: str,
    namespace: str,
    source_uris: list[str],
    versions: list[int] | None = None,
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int], datetime]:
    """When each ingestion of these documents was retired, by (source_uri, doc_version):
    the earliest time under any model. With `versions`, of those stamps alone. An
    ingestion that is live has no entry."""
    if not source_uris:
        return {}
    narrowed = "" if versions is None else " AND doc_version IN {vs:Array(UInt64)}"
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri, doc_version, min(superseded_at) AS retired_at"
        f" FROM {SUPERSESSIONS_TABLE} WHERE {_NS} AND source_uri IN {{uris:Array(String)}}"
        f"{narrowed} GROUP BY source_uri, doc_version",
        params={"org": org, "ns": namespace, "uris": source_uris, "vs": versions or []},
    )
    return {(str(r["source_uri"]), int(r["doc_version"])): r["retired_at"] for r in rows}


async def retired_in_second(
    org: str,
    namespace: str,
    k_s: datetime,
    *,
    source_uri: str = "",
    besides: list[str] | None = None,
    ch: _CHClient | None = None,
) -> int:
    """How many documents of the namespace (or whether `source_uri`) have an ingestion
    retired in the second `k_s`: a retirement is recorded to the second, so one made
    later in that second than the time asked counts as made by it. The documents in
    `besides` are left out: the caller counted them."""
    one = " AND source_uri = {uri:String}" if source_uri else ""
    rest = " AND source_uri NOT IN {besides:Array(String)}" if besides else ""
    row = await (ch or _default_client()).query_one(
        f"SELECT uniqExact(source_uri) AS n FROM {SUPERSESSIONS_TABLE}"
        f" WHERE {_NS}{one}{rest} AND superseded_at = {{k_s:DateTime}}",
        params={
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "besides": besides or [],
            "k_s": k_s,
        },
    )
    return int(row["n"]) if row else 0


async def other_model_ingestions(
    where: list[str], params: dict[str, Any], *, limit: int, ch: _CHClient | None = None
) -> list[tuple[str, int]]:
    """The first `limit` ingestions, by address and stamp, with a chunk under the
    caller's scope (`where` with its `params`), each as (source_uri, doc_version). A
    search at a record time builds that scope for the chunks its legs do not read: those
    live then inside its filters under any embedding model but its own
    (`search._where`). That model is in the table's sort key after the namespace, so a
    namespace written under one model reads no chunk row and no retirement. No text is
    read unless a filter matches on it. An ingestion stored under the search's model too
    is returned: `ingestions_at` says of each whether the legs read it."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT source_uri, doc_version FROM loom.chunks"
        f" WHERE {' AND '.join(where)} ORDER BY source_uri, doc_version LIMIT {{limit:UInt32}}",
        # The statement names no vector: the query's is not sent with it.
        params={**{k: v for k, v in params.items() if k not in ("q", "top_k")}, "limit": limit},
        **lexical.text_index_settings(where),
    )
    return [(str(r["source_uri"]), int(r["doc_version"])) for r in rows]


async def retained_from(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """The stamp of the namespace's oldest stored ingestion; 0 when it stores none."""
    row = await (ch or _default_client()).query_one(
        f"SELECT min(doc_version) AS v, count() AS n FROM loom.chunks"
        f" WHERE {_NS} AND doc_superseded_at IS NULL",
        params={"org": org, "ns": namespace},
    )
    return int(row["v"]) if row and int(row["n"]) else 0


async def holds_imported(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the namespace holds a document row of class `imported`, the class whose
    replaced versions the retired-version purge deletes. No `FINAL`: a row of that class
    a later write replaced counts until a merge drops it, which only adds a gap."""
    row = await (ch or _default_client()).query_one(
        f"SELECT 1 AS held FROM loom.documents WHERE {_NS} AND source_class = 'imported' LIMIT 1",
        params={"org": org, "ns": namespace},
    )
    return row is not None


async def document_ingestions(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Each document's ingestions, newest first, at most `REVISIONS_LISTED + 1` a
    document (one more means cut): the stamp, the revision its chunks record (0 for
    chunks written before they recorded one) and its chunk count under the model it was
    written with. An ingestion with a chunk an erasure stamped is left out."""
    if not source_uris:
        return []
    return await (ch or _default_client()).query_all(
        f"""
        SELECT source_uri, doc_version, max(revision) AS revision, max(n) AS passages
        FROM (
            SELECT source_uri, doc_version, embedding_model,
                   max({_REVISION}) AS revision, count() AS n,
                   countIf(doc_superseded_at IS NOT NULL) AS erased
            FROM loom.chunks
            WHERE {_NS} AND source_uri IN {{uris:Array(String)}}
            GROUP BY source_uri, doc_version, embedding_model
        )
        GROUP BY source_uri, doc_version
        HAVING sum(erased) = 0
        ORDER BY source_uri, doc_version DESC
        LIMIT {{cap:UInt32}} BY source_uri
        """,
        params={"org": org, "ns": namespace, "uris": source_uris, "cap": REVISIONS_LISTED + 1},
    )
