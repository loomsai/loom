"""The statements of the near-duplicate rule of the document check, over `loom.chunks`.

Every read is of one namespace and one embedding model, the prefix of the table's sort
key, and of live chunks only (`live_chunk_sql`); a placeholder chunk (`embedding_dim = 0`)
and a chunk of a passage the original hid (`hidden = 1`) are never compared. The vectors
are read as fixed-width RowBinary rows
(`server.knowledge.domain.near_duplicates.decode_rows`), never decoded into Python
lists: pages of chunks as BFloat16 for the projection, and the full vectors of the
candidate sections alone, summed as Float32, for the verification. Every list a
statement binds is cut to what one form field carries (`server.core.ch_params`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from server.core import ch_params
from server.core.repo_base import _default_client
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.domain.near_duplicates import VectorPage

# not a setting: the documents one count reads; past it a report is partial
COUNTS_MAX = 200_000

_SCOPE = (
    "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
    f" AND {live_chunk_sql(namespace='ns', model='model')} AND hidden = 0"
)
# A document a person or an agent kept out of the content checks, by its own switch or by
# `loom-check: false` frontmatter.
_CHECKED_OUT = """
    SELECT source_uri FROM loom.documents FINAL
    WHERE org = {org:String} AND namespace = {ns:String} AND check_off = 1
    UNION ALL
    SELECT source_uri FROM loom.document_parses FINAL
    WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL
      AND fm_check = 0"""
_SECTION_IDX = "toUInt32(JSONExtractUInt(chunk_metadata, 'section_idx'))"
_PATH_RAW = "JSONExtractRaw(chunk_metadata, 'section_path')"
_START = "JSONExtractUInt(chunk_metadata, 'char_start')"


class SectionCount(TypedDict):
    """A document's live chunks under the model: its newest live version, its sections,
    one past its highest chunk_idx (of every live version) and the vectors' width."""

    source_uri: str
    doc_version: int
    sections: int
    idx_end: int  # what `nd.vector_pages` cuts by: hidden chunks leave gaps below it
    dim: int


async def section_counts(
    org: str, namespace: str, *, model: str, ch: Any = None
) -> list[SectionCount]:
    """Each live document of the namespace with chunks embedded by `model`, in source_uri
    order, at most COUNTS_MAX, documents kept out of the content checks left out. Reads
    no text and no vector."""
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT source_uri, max(doc_version) AS newest_version,
               uniqExact({_SECTION_IDX}, {_PATH_RAW}) AS sections,
               max(chunk_idx) + 1 AS idx_end, max(embedding_dim) AS dim
        FROM loom.chunks
        WHERE {_SCOPE} AND embedding_dim > 0
          AND source_uri NOT IN ({_CHECKED_OUT})
        GROUP BY source_uri
        ORDER BY source_uri
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "ns": namespace, "model": model, "n": COUNTS_MAX},
    )
    return [
        SectionCount(
            source_uri=str(r["source_uri"]),
            doc_version=int(r["newest_version"]),
            sections=int(r["sections"]),
            idx_end=int(r["idx_end"]),
            dim=int(r["dim"]),
        )
        for r in rows
    ]


class SectionSpan(TypedDict):
    """One section of a compared document, as its chunks hold it: its index and heading
    path in the chunks' metadata, where it starts and how many characters its chunks
    cover."""

    source_uri: str
    section_idx: int
    path_raw: str  # the chunks' `section_path` as JSON text; '' for none
    char_start: int
    chars: int


async def section_spans(
    org: str,
    namespace: str,
    *,
    model: str,
    versions: Sequence[tuple[str, int]],
    min_chars: int,
    limit: int,
    ch: Any = None,
) -> list[SectionSpan]:
    """The sections whose compared chunks cover at least `min_chars` characters, of the
    documents `versions` names, each (source_uri, doc_version) in source_uri order: at most
    `limit`, in (source_uri, section_idx, path) order. Overlapping windows count once, and
    a hidden passage between two chunks not at all. Reads no vector; one statement for the
    versions one parameter carries."""
    client = ch or _default_client()
    rows: list[dict[str, Any]] = []
    for part in ch_params.chunks([(u, int(v)) for u, v in versions]):
        if len(rows) >= limit:
            break
        rows += await client.query_all(
            f"""
            SELECT source_uri, {_SECTION_IDX} AS section_idx, {_PATH_RAW} AS path_raw,
                   min({_START}) AS char_start,
                   intervalLengthSum({_START}, {_START} + lengthUTF8(content)) AS chars
            FROM loom.chunks
            WHERE {_SCOPE} AND embedding_dim > 0
              AND source_uri >= {{first:String}} AND source_uri <= {{last:String}}
              AND (source_uri, doc_version) IN {{versions:Array(Tuple(String, UInt64))}}
            GROUP BY source_uri, section_idx, path_raw
            HAVING chars >= {{min_chars:UInt32}}
            ORDER BY source_uri, section_idx, path_raw
            LIMIT {{n:UInt32}}
            """,
            {
                "org": org,
                "ns": namespace,
                "model": model,
                "first": part[0][0],
                "last": part[-1][0],
                "versions": part,
                "min_chars": int(min_chars),
                "n": limit - len(rows),
            },
        )
    return [
        SectionSpan(
            source_uri=str(r["source_uri"]),
            section_idx=int(r["section_idx"]),
            path_raw=str(r["path_raw"]),
            char_start=int(r["char_start"]),
            chars=int(r["chars"]),
        )
        for r in rows
    ]


def page_widths(uri: str, version: int) -> tuple[int, int]:
    """The bytes one document adds to `section_vectors_page`'s `uris` and `versions`
    parameters (`nd.vector_pages` cuts a page before either passes a form field)."""
    return ch_params.rendered_width(uri), ch_params.rendered_width((uri, version))


async def section_vectors_page(
    org: str, namespace: str, *, model: str, dim: int, page: VectorPage, ch: Any = None
) -> bytes:
    """The chunk vectors of one page as RowBinary rows (page-local document ordinal
    UInt16, section_idx UInt32, the vector as Array(BFloat16) of `dim`), in (source_uri,
    chunk_idx) order. BFloat16 is the column's type: a cast to Float32 would double the
    bytes and take most of the statement's time."""
    ch = ch or _default_client()
    return bytes(
        await ch.raw_bytes(
            f"""
            SELECT toUInt16(indexOf({{uris:Array(String)}}, source_uri) - 1) AS doc_ord,
                   {_SECTION_IDX} AS section_idx,
                   CAST(embedding AS Array(BFloat16)) AS v
            FROM loom.chunks
            WHERE {_SCOPE}
              AND source_uri >= {{first:String}} AND source_uri <= {{last:String}}
              AND (source_uri, doc_version) IN {{versions:Array(Tuple(String, UInt64))}}
              AND chunk_idx >= {{from_idx:UInt32}} AND chunk_idx < {{to_idx:UInt32}}
              AND embedding_dim = {{dim:UInt16}} AND length(embedding) = {{dim:UInt16}}
            ORDER BY source_uri, chunk_idx
            LIMIT {{n:UInt32}}
            FORMAT RowBinary
            """,
            {
                "org": org,
                "ns": namespace,
                "model": model,
                "uris": list(page.uris),
                "first": page.uris[0],
                "last": page.uris[-1],
                "versions": list(zip(page.uris, page.versions, strict=True)),
                "from_idx": page.from_idx,
                "to_idx": page.to_idx,
                "dim": int(dim),
                "n": int(page.rows),
            },
        )
    )


async def section_vectors(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    sections: Sequence[tuple[str, int, str]],
    versions: Mapping[str, int],
    ch: Any = None,
) -> bytes:
    """The full vector (the sum of its live chunks' vectors) of each of `sections`, each a
    (source_uri, section_idx, path_raw) of a document whose compared version `versions`
    gives, as RowBinary rows: the section's ordinal in `sections` (UInt16) and the vector
    as Array(Float32) of `dim`, in ordinal order. A section with no live chunk has no row.
    One statement for the sections one parameter carries."""
    ch = ch or _default_client()
    out: list[bytes] = []
    offset = 0
    for part in ch_params.chunks_multi(
        [(u, int(i), p) for u, i, p in sections],
        widths=lambda s: (
            ch_params.rendered_width(s),
            ch_params.rendered_width(s[0]),
            ch_params.rendered_width((s[0], versions[s[0]])),
        ),
    ):
        uris = sorted({s[0] for s in part})
        out.append(
            await ch.raw_bytes(
                f"""
                SELECT toUInt16(indexOf({{sections:Array(Tuple(String, UInt64, String))}},
                                        (source_uri, section_idx, path_raw))
                                - 1 + {{offset:UInt32}}) AS sec_ord,
                       CAST(sumForEach(v) AS Array(Float32)) AS vector
                FROM (
                    SELECT source_uri,
                           JSONExtractUInt(chunk_metadata, 'section_idx') AS section_idx,
                           {_PATH_RAW} AS path_raw, CAST(embedding AS Array(Float32)) AS v
                    FROM loom.chunks
                    WHERE {_SCOPE}
                      AND embedding_dim = {{dim:UInt16}} AND length(embedding) = {{dim:UInt16}}
                      AND source_uri IN {{uris:Array(String)}}
                      AND (source_uri, doc_version) IN {{versions:Array(Tuple(String, UInt64))}}
                )
                WHERE (source_uri, section_idx, path_raw)
                      IN {{sections:Array(Tuple(String, UInt64, String))}}
                GROUP BY source_uri, section_idx, path_raw
                ORDER BY sec_ord
                LIMIT {{n:UInt32}}
                FORMAT RowBinary
                """,
                {
                    "org": org,
                    "ns": namespace,
                    "model": model,
                    "dim": int(dim),
                    "uris": uris,
                    "versions": [(u, int(versions[u])) for u in uris],
                    "sections": part,
                    "offset": offset,
                    "n": len(part),
                },
            )
        )
        offset += len(part)
    return b"".join(out)


async def other_model_documents(org: str, namespace: str, *, model: str, ch: Any = None) -> int:
    """How many of the namespace's documents have live chunks under another model, hidden
    passages' chunks left out as the comparison leaves them."""
    row = await (ch or _default_client()).query_one(
        f"""
        SELECT uniqExact(source_uri) AS documents FROM loom.chunks
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND embedding_model != {{model:String}} AND {live_chunk_sql(namespace="ns")}
          AND hidden = 0
        LIMIT 1
        """,
        {"org": org, "ns": namespace, "model": model},
    )
    return int(row["documents"]) if row else 0
