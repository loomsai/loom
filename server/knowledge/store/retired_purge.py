"""The statements of the retired-version purge (`server/knowledge/workers/retired_purge.py`):
the keyset walk over `loom.chunk_supersessions`, which of a batch's documents may lose
their retired versions, the deletes of their chunks, their postings and their retirement
rows, whether a namespace holds a posting, and the read that ends a pass while a mutation
of one of those tables, or of the turn maps the pass deletes, is unfinished.

The walk names no org: it is the worker's own, over every namespace, a page at a time
in the table's sort order. Every other statement binds the org and the namespace of
the rows it reads or deletes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.core.ch import sequential_reads
from server.core.ch_names import split_table
from server.core.repo_base import _CHClient
from server.knowledge.domain.legal_holds import HELD_DOCUMENTS_SQL
from server.knowledge.store import chunk_terms

# A retired version's key in the side table: (org, namespace, embedding model, address,
# ingestion stamp). The walk's cursor is the last key it read.
Key = tuple[str, str, str, str, int]
# A version inside one namespace, as the deletes bind it.
Version = tuple[str, str, int]

START: Key = ("", "", "", "", 0)

_RETIRED = """
SELECT org, namespace, embedding_model, source_uri, doc_version, superseded_at
FROM loom.chunk_supersessions FINAL
WHERE superseded_at < {cutoff:DateTime}
  AND (org, namespace, embedding_model, source_uri, doc_version)
      > {after:Tuple(String, String, String, String, UInt64)}
ORDER BY org, namespace, embedding_model, source_uri, doc_version
LIMIT {batch:UInt32}
"""

# The documents of a namespace whose retired versions may go: the row exists, its class
# is `imported`, it is live or was deleted before the restore window began, and it was
# stamped before `written_before`. A document of another class, one with no row, one
# deleted inside the window and one written since are not returned.
_PURGEABLE = """
SELECT source_uri, revision, superseded_at IS NOT NULL AS deleted
FROM loom.documents FINAL
WHERE org = {org:String} AND namespace = {namespace:String}
  AND source_uri IN {uris:Array(String)}
  AND source_class = 'imported'
  AND (superseded_at IS NULL OR superseded_at < {deleted_before:DateTime})
  AND version < {written_before:UInt64}
"""
# Appended in a namespace with an active legal hold: a held document keeps every version.
# A target of a kind this build does not know fails the statement.
_NOT_HELD = "  AND (namespace, source_uri) NOT IN (" + HELD_DOCUMENTS_SQL + ")\n"

_OF_VERSIONS = (
    "WHERE org = {org:String} AND namespace = {namespace:String} "
    "AND (embedding_model, source_uri, doc_version) "
    "IN {rows:Array(Tuple(String, String, UInt64))}"
)
# The statement returns once every replica holds the mask, so the supersession rows
# leave only after no replica serves the version's chunks.
_DELETE_SETTINGS = {"lightweight_deletes_sync": 2}

PURGED_TABLES = ("loom.chunks", "loom.chunk_supersessions", "loom.discussion_turns")
# The postings of loom.chunks. Its last delete of a list of versions is not waited for
# (`chunk_terms.delete_versions`), so a pass counts its mutations until it has sent
# that delete: later, an unfinished one may be its own.
POSTINGS_TABLE = "loom.chunk_terms"
# One row when the namespace holds a posting: a read of the first granule of its key range.
_HOLDS_POSTINGS = """
SELECT count() AS n FROM (
    SELECT 1 FROM loom.chunk_terms
    WHERE org = {org:String} AND namespace = {namespace:String}
    LIMIT 1
)
"""
_UNFINISHED = """
SELECT count() AS n FROM system.mutations
WHERE database = {db:String} AND table IN {tables:Array(String)} AND is_done = 0
"""


async def retired_before(
    ch: _CHClient, cutoff: datetime, after: Key, batch: int
) -> list[dict[str, object]]:
    """The next `batch` versions retired before `cutoff`, in key order after `after`."""
    return await ch.query_all(
        _RETIRED, params={"cutoff": cutoff, "after": tuple(after), "batch": batch}
    )


class Purgeable(NamedTuple):
    """A document whose retired versions may go, as the row that admitted it reads: the
    revision its text was last written as, and whether it was deleted (then before the
    restore window, so that revision is served no more either)."""

    revision: int
    deleted: bool


async def purgeable_documents(
    ch: _CHClient,
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    deleted_before: datetime,
    written_before: int,
    holds: Mapping[str, Any] | None = None,
) -> dict[str, Purgeable]:
    """Which of these addresses hold an imported document that is live, or was deleted
    before `deleted_before`, in a row stamped before `written_before` (a document
    version, epoch nanoseconds), each with its row's revision. With `holds`, the
    namespace's hold parameters when it has an active legal hold
    (`legal_holds.held_params_of`), none a hold covers. `uris` fits one bound parameter
    (`ch_params.chunks`)."""
    with sequential_reads():
        rows = await ch.query_all(
            _PURGEABLE + (_NOT_HELD if holds else ""),
            params={
                "org": org,
                "namespace": namespace,
                "uris": list(uris),
                "deleted_before": deleted_before,
                "written_before": written_before,
                **(holds or {}),
            },
        )
    return {str(r["source_uri"]): Purgeable(int(r["revision"]), bool(r["deleted"])) for r in rows}


async def delete_chunks(
    ch: _CHClient, org: str, namespace: str, versions: Sequence[Version]
) -> None:
    """Mask the chunk rows of these versions. `versions` fits one bound parameter."""
    await ch.execute(
        f"DELETE FROM loom.chunks {_OF_VERSIONS}",
        params={"org": org, "namespace": namespace, "rows": [tuple(v) for v in versions]},
        settings=_DELETE_SETTINGS,
    )


async def holds_postings(ch: _CHClient, org: str, namespace: str) -> bool:
    """Whether the namespace holds a posting. A pass sends the postings' deletes only
    when it does: each is a mutation that visits every part of `loom.chunk_terms`."""
    row = await ch.query_one(_HOLDS_POSTINGS, {"org": org, "namespace": namespace})
    return bool(int((row or {}).get("n") or 0))


async def delete_postings(
    ch: _CHClient, org: str, namespace: str, versions: Sequence[Version]
) -> bool:
    """Delete the postings of these versions, whose chunks `delete_chunks` masked first.
    A posting names no model: `chunk_terms.delete_versions` takes each version's address
    and stamp. False when term rows stayed (a chunk of the versions was written after
    their delete), so their chunk rows did."""
    return await chunk_terms.delete_versions(
        org, namespace, [(uri, version) for _model, uri, version in versions], ch=ch
    )


async def delete_supersessions(
    ch: _CHClient, org: str, namespace: str, versions: Sequence[Version]
) -> None:
    """Remove the retirement rows of these versions, whose chunks `delete_chunks` masked
    and whose postings `delete_postings` removed first: a retirement row removed while
    its chunks are readable makes them live, and one removed while its postings are
    stored has the lexical leg rank a version that has no row."""
    await ch.execute(
        f"DELETE FROM loom.chunk_supersessions {_OF_VERSIONS}",
        params={"org": org, "namespace": namespace, "rows": [tuple(v) for v in versions]},
        settings=_DELETE_SETTINGS,
    )


async def unfinished_mutations(ch: _CHClient, *, postings: bool = True) -> int:
    """How many mutations of `loom.chunks`, `loom.chunk_supersessions` and
    `loom.discussion_turns`, and with `postings` of `loom.chunk_terms`, are unfinished:
    an erasure's, a reclaim's, the postings fill's, or a delete of this purge that a
    replica has yet to apply."""
    tables = (*PURGED_TABLES, POSTINGS_TABLE) if postings else PURGED_TABLES
    db = split_table(PURGED_TABLES[0])[0]
    row = await ch.query_one(_UNFINISHED, {"db": db, "tables": [split_table(t)[1] for t in tables]})
    return int((row or {}).get("n") or 0)
