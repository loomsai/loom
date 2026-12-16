"""The statements of a namespace's memory vector index: the rows a write copies into
`loom.memory_vectors`, what the index build (`server/core/vectors/index/build.py`) sends
on `loom.memory_embeddings` and the index table, and the selection's count. The module
is the build's `IndexStore`. The statements on `loom.memory_vector_state` are core's
(`server/core/vectors/index/state.py`).

Every insert into `loom.memory_vectors` carries `materialize_skip_indexes_on_insert =
0`: the part is written without its graph, so the statement costs what the embeddings
insert beside it costs, and a merge builds the graph. A part without a graph is
scanned. A write sends its index rows before its search documents, in blocks of at
most 100 index partitions: a write that cannot send them fails before a search document
goes in.

The source is read `FINAL`, and its row predicate is a `WHERE` term, which ClickHouse
applies after the versions collapse: the statements set `optimize_move_to_prewhere_if_final
= 0` and `use_skip_indexes_if_final = 0`, so no profile moves it before the collapse,
where it would pick an older version under a deleted head.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from server.core.ch import statement_timeout
from server.core.ch_writes import partition_blocks
from server.core.repo_base import _CHClient, _default_client
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import (
    COUNT_NAMES,
    FILL_TIME_LIMIT_SECONDS,
    METHOD,
    RESCORED_ROWS_PER_GRAPH,
)
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.domain.vector_index import (
    INDEX_COLUMNS,
    MEMORY_INDEX,
    Key,
    Size,
    index_rows,
    partition,
)

INDEX_INSERT_SETTINGS: dict[str, Any] = {
    "async_insert": 0,
    "wait_for_async_insert": 1,
    "materialize_skip_indexes_on_insert": 0,
}
# Every read of the source under `FINAL`: the row predicate stays after the collapse.
SOURCE_SETTINGS: dict[str, Any] = {
    "optimize_move_to_prewhere_if_final": 0,
    "use_skip_indexes_if_final": 0,
}

_COLUMNS = ", ".join(INDEX_COLUMNS)
_OF_INDEX = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
# A row's key and a walk's cursor. The scope is compared as text, in the order its
# enum gives ('private' before 'shared').
_KEY = "toString(scope), agent, user_id, session_id, memory_key, version"
# The key as a statement returns it, the scope under a name of its own: an alias named
# `scope` would shadow the column in the statement's filters.
_KEY_SELECT = "toString(scope) AS scope_name, agent, user_id, session_id, memory_key, version"
_NAMED_KEY = "scope_name, agent, user_id, session_id, memory_key, version"
_CURSOR = "(toString(scope), agent, user_id, session_id, memory_key)"
_CURSOR_TYPE = "Tuple(String, String, String, String, String)"
_AFTER = f"{_CURSOR} > {{after:{_CURSOR_TYPE}}}"
_RANGE = f"{_AFTER} AND {_CURSOR} <= {{upto:{_CURSOR_TYPE}}}"
# The row predicate's fixed terms (`vector_index.servable`), then the model and width
# the build names.
_SERVABLE = (
    "tombstoned_at IS NULL AND "
    + served_status_sql()
    + " AND memory_type NOT IN ("
    + ", ".join(f"'{t}'" for t in excluded_from_unfiltered_search())
    + ") AND embedding_model = {model:String}"
)
_INDEXABLE = (
    f"{_SERVABLE} AND embedding_dim = {{dim:UInt16}} AND length(embedding) = {{dim:UInt16}}"
)
_SOURCE = "loom.memory_embeddings FINAL WHERE org = {org:String} AND namespace = {ns:String}"

# Where a batch that starts after `after` ends: the cursor of the last of the next `n`
# source rows of the model, and how many there were.
BATCH_END = (
    f"SELECT max(c) AS upto, count() AS n FROM (SELECT {_CURSOR} AS c "
    f"FROM loom.memory_embeddings WHERE {_OF_INDEX} AND c > {{after:{_CURSOR_TYPE}}} "
    "ORDER BY c LIMIT {n:UInt32})"
)
# The servable heads of a range that hold no index row. One row per key: FINAL leaves
# a key's head alone.
_MISSING_ROWS = (
    f"FROM {_SOURCE} AND {_RANGE} AND {_INDEXABLE} AND ({_KEY}) NOT IN ("
    f"SELECT {_KEY} FROM loom.memory_vectors WHERE {_OF_INDEX} AND {_RANGE})"
)
MISSING = f"SELECT count() AS n {_MISSING_ROWS}"
# The fill: the index rows of at most `rows` of those heads, copied inside ClickHouse.
# The rows keep their source's retention stamps: a copy within one (org, namespace).
_FILL_COLUMNS = ", ".join((*INDEX_COLUMNS, *STAMP_COLUMNS))
FILL = (
    f"INSERT INTO loom.memory_vectors ({_FILL_COLUMNS}) SELECT {_FILL_COLUMNS} "
    f"{_MISSING_ROWS} LIMIT {{rows:UInt32}}"
)
# How much sooner than FILL_TIME_LIMIT_SECONDS a fill statement is stopped, as for the
# document index.
# not a setting: the wait before a drop is derived from the same limit.
FILL_COMMIT_MARGIN_SECONDS = 20
FILL_SECONDS = FILL_TIME_LIMIT_SECONDS - FILL_COMMIT_MARGIN_SECONDS
FILL_SETTINGS: dict[str, Any] = {
    **INDEX_INSERT_SETTINGS,
    **SOURCE_SETTINGS,
    "max_execution_time": FILL_SECONDS,
}


def _counts(span: str) -> str:
    """The index rows of a range, their distinct keys, and their dead rows: those that
    are not the servable head of their key."""
    return (
        f"SELECT count() AS n, uniqExact({_KEY}) AS keys, countIf(({_KEY}) NOT IN ("
        f"SELECT {_KEY} FROM {_SOURCE} AND {span} AND {_SERVABLE})) AS dead "
        f"FROM loom.memory_vectors WHERE {_OF_INDEX} AND {span}"
    )


# A walk counts the index one batch of the cursor at a time, so no statement reads the
# whole partition.
COUNTS = _counts(_RANGE)
# Past the last cursor that holds a source row: the rows of keys that are gone lie there.
COUNTS_TAIL = _counts(_AFTER)
COUNTS_SETTINGS: dict[str, Any] = {**SOURCE_SETTINGS, "max_execution_time": FILL_TIME_LIMIT_SECONDS}
PARTITION_IDS = (
    "SELECT DISTINCT _partition_id AS partition_id, toString(scope) AS scope "
    f"FROM loom.memory_vectors WHERE {_OF_INDEX} ORDER BY partition_id"
)
# The active parts of those partitions on the replica that answers, by partition, as
# `server/knowledge/store/vector_index.py` reads them for the document index.
PARTS = (
    "SELECT partition_id, count() AS parts, sum(rows) AS n, "
    "sum(if(secondary_indices_uncompressed_bytes > 0, least(rows, {graph_rows:UInt32}), rows)) "
    "AS estimate, sum(secondary_indices_uncompressed_bytes) AS graph_bytes, "
    "sum(bytes_on_disk) AS disk_bytes FROM system.parts "
    "WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND partition_id IN {ids:Array(String)} GROUP BY partition_id"
)
_SAMPLE = f"SELECT {_KEY_SELECT} FROM loom.memory_vectors WHERE {_OF_INDEX}"
SAMPLE_ONE = f"{_SAMPLE} LIMIT 1"
SAMPLE = f"{_SAMPLE} ORDER BY cityHash64({_KEY}), {_KEY} LIMIT {{n:UInt32}}"
_KEY_TYPE = "Tuple(String, String, String, String, String, UInt64)"
HELD_KEYS = (
    f"SELECT uniqExact({_KEY}) AS n FROM loom.memory_vectors WHERE {_OF_INDEX} "
    f"AND ({_KEY}) IN {{keys:Array({_KEY_TYPE})}}"
)
# The build's own reads search for a vector the index stores, named by its key, as
# the document index's do: the vector is a scalar subquery, so none passes through the
# process, and a key that left the index fails the statement.
_OF_KEY = (
    "({of_scope:String}, {of_agent:String}, {of_user:String}, {of_session:String}, "
    "{of_key:String}, {of_v:UInt64})"
)
_OF_IDENTITY = (
    "({of_scope:String}, {of_agent:String}, {of_user:String}, {of_session:String}, {of_key:String})"
)
_STORED_VECTOR = (
    "(SELECT any(CAST(embedding AS Array(Float32))) FROM loom.memory_vectors "
    f"WHERE {_OF_INDEX} AND ({_KEY}) = {_OF_KEY})"
)
# The candidates of the stored vector through the graph of its own partition. The
# `WHERE` holds partition-key columns only, so ClickHouse filters nothing after the
# graph.
CANDIDATES_OF_STORED = (
    f"WITH {_STORED_VECTOR} AS q SELECT {_KEY_SELECT}, cosineDistance(embedding, q) AS distance "
    f"FROM loom.memory_vectors WHERE {_OF_INDEX} AND scope = {{of_scope:String}} "
    "ORDER BY distance ASC LIMIT {c:UInt32}"
)
# What the recall check keeps of those candidates: the nearest `k` rows, without the
# rows of the key the vector came from. A dead row takes one of the spare keys.
NEAREST_KEYS = (
    f"SELECT {_NAMED_KEY}, distance FROM ({CANDIDATES_OF_STORED}) "
    "WHERE (scope_name, agent, user_id, session_id, memory_key) != "
    f"{_OF_IDENTITY} ORDER BY distance ASC, {_NAMED_KEY} LIMIT 1 BY {_NAMED_KEY} "
    "LIMIT {k:UInt32}"
)
# The nearest servable heads of that vector in its scope by the exact scan of the
# source, the vector's own key left out: what the recall check compares with.
EXACT_NEIGHBOURS = (
    f"SELECT {_KEY_SELECT}, cosineDistance(embedding, {_STORED_VECTOR}) AS distance "
    f"FROM {_SOURCE} AND scope = {{of_scope:String}} AND {_INDEXABLE} "
    f"AND {_CURSOR} != {_OF_IDENTITY} ORDER BY distance ASC, {_NAMED_KEY} LIMIT {{k:UInt32}}"
)
# The namespaces that hold a row of the index table and no `method` row.
ORPHANS = (
    "SELECT org, namespace FROM "
    "(SELECT org, namespace FROM loom.memory_vectors GROUP BY org, namespace) "
    "WHERE (org, namespace) NOT IN (SELECT org, namespace FROM loom.memory_vector_state FINAL "
    f"WHERE slot = '{METHOD}') ORDER BY org, namespace"
)
# The selection's count: every row of each namespace, the read set of a private
# namespace-wide search's exact scan (`embeddings.namespace_vector_rows` counts the
# same, with no width filter), its shared rows, and its rows with no tombstone, which
# the choice ranks by. An erasure and a namespace clear set `tombstoned_at` on every
# version, so an erased namespace counts no live row; a deleted key's older versions
# count until a merge collapses them. Namespaces under half the floor of live rows can
# neither be chosen nor keep an index, so they are left out of the answer.
SIZES = (
    "SELECT org, namespace, count() AS rows, countIf(scope = 'shared') AS shared_rows, "
    "countIf(tombstoned_at IS NULL) AS live_rows "
    "FROM loom.memory_embeddings GROUP BY org, namespace "
    "HAVING live_rows >= intDiv({min_rows:UInt64}, 2) ORDER BY org, namespace"
)
SIZES_SETTINGS: dict[str, Any] = {"max_execution_time": 60}
_HEX = re.compile(r"[0-9a-f]+")


# --- The writes ---


async def insert_index_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Index rows, in blocks of at most 100 index partitions: one write's rows span
    as many partitions as the orgs and namespaces of its batch."""
    client = ch or _default_client()
    for block in partition_blocks(rows, partition):
        await client.insert("loom.memory_vectors", block, settings=INDEX_INSERT_SETTINGS)


# The model and width each namespace of an org takes index rows of, by org.
Targets = dict[str, dict[str, tuple[str, int]]]


async def read_targets(rows: Sequence[Mapping[str, Any]]) -> Targets:
    """The index targets of the orgs of a batch of `loom.memory_embeddings` rows, from
    each org's cached state (`index_state.index_targets`), the orgs read concurrently.
    An org whose state cannot be read takes none: the build's walk copies its rows.
    With the index turned off for the deployment no statement is sent. A caller that
    holds locks to write the batch reads these once before it takes them, to warm the
    cache, and again inside them right before the index insert."""
    if index_state.disabled(MEMORY_INDEX):
        return {}
    orgs = sorted({str(r["org"]) for r in rows})
    found = await asyncio.gather(*(index_state.index_targets(MEMORY_INDEX, org) for org in orgs))
    return {org: targets for org, targets in zip(orgs, found, strict=True) if targets}


async def write_index_rows(
    rows: Sequence[dict[str, Any]], targets: Targets, *, ch: _CHClient | None = None
) -> None:
    """The index rows of a batch of `loom.memory_embeddings` rows, sent before the batch
    itself: every row that meets the row predicate, of a namespace `targets` names
    (`read_targets`, `vector_index.index_rows`)."""
    out: list[dict[str, Any]] = []
    for org, of_org in targets.items():
        out += index_rows((r for r in rows if r["org"] == org), targets=of_org)
    if out:
        await insert_index_rows(out, ch=ch)


# --- The selection ---


async def sizes(*, min_rows: int, ch: _CHClient | None = None) -> list[Size]:
    """Every namespace of the deployment with at least half of `min_rows` live rows."""
    rows = await (ch or _default_client()).query_all(
        SIZES, params={"min_rows": min_rows}, settings=SIZES_SETTINGS
    )
    return [
        Size(
            str(r["org"]),
            str(r["namespace"]),
            int(r["rows"]),
            int(r["shared_rows"]),
            int(r["live_rows"]),
        )
        for r in rows
    ]


# --- The index build ---


def _cursor(raw: str) -> tuple[str, str, str, str, str]:
    """A walk's cursor as the statements bind it; the start for ''."""
    if not raw:
        return ("", "", "", "", "")
    scope, agent, user_id, session_id, memory_key = json.loads(raw)
    return str(scope), str(agent), str(user_id), str(session_id), str(memory_key)


async def batch_end(
    org: str, namespace: str, *, model: str, after: str, rows: int, ch: _CHClient | None = None
) -> tuple[str, bool]:
    """The cursor a batch of about `rows` source rows after `after` ends at, and whether
    it is the namespace's last. ('', True) when no row follows `after`."""
    row = await (ch or _default_client()).query_one(
        BATCH_END,
        {"org": org, "ns": namespace, "model": model, "after": _cursor(after), "n": rows},
    )
    n = int((row or {}).get("n") or 0)
    return (json.dumps(list(row["upto"])) if row and n else "", n < rows)


def _range_params(
    org: str, namespace: str, model: str, dim: int, after: str, upto: str
) -> dict[str, Any]:
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "dim": dim,
        "after": _cursor(after),
        "upto": _cursor(upto),
    }


async def missing(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    after: str,
    upto: str,
    ch: _CHClient | None = None,
) -> int:
    """The servable heads of a range that hold no index row."""
    rows = await (ch or _default_client()).query_all(
        MISSING, _range_params(org, namespace, model, dim, after, upto), settings=SOURCE_SETTINGS
    )
    return int(rows[0]["n"] or 0) if rows else 0


async def fill(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    after: str,
    upto: str,
    rows: int,
    ch: _CHClient | None = None,
) -> None:
    """Copy the index rows of at most `rows` of those heads, inside ClickHouse: no
    vector passes through the process, and the part is written without its graph."""
    with statement_timeout(FILL_SECONDS):
        await (ch or _default_client()).execute(
            FILL,
            params={**_range_params(org, namespace, model, dim, after, upto), "rows": rows},
            settings=FILL_SETTINGS,
        )


async def counts(
    org: str,
    namespace: str,
    *,
    model: str,
    after: str,
    upto: str | None,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The index rows of the cursors after `after` up to `upto`, or of every cursor
    after `after` for None: how many (`n`), their distinct keys (`keys`) and the dead
    rows among them (`dead`)."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "model": model, "after": _cursor(after)}
    with statement_timeout(FILL_TIME_LIMIT_SECONDS):
        rows = await (ch or _default_client()).query_all(
            COUNTS_TAIL if upto is None else COUNTS,
            params=params if upto is None else {**params, "upto": _cursor(upto)},
            settings=COUNTS_SETTINGS,
        )
    return {name: int(rows[0][name]) for name in COUNT_NAMES}


async def parts(
    org: str, namespace: str, *, model: str, ch: _CHClient | None = None
) -> dict[str, Any]:
    """The index's active parts on the replica that answers: how many (`parts`), their
    rows (`n`), the rescoring estimate (`estimate`), the bytes of their graphs
    (`graph_bytes`) and on disk (`disk_bytes`), and the rows of each scope's partition
    (`partition_rows`), which a search compares its candidates with. The partition ids
    are read under the namespace's own predicate and checked to be hexadecimal before
    they name a partition."""
    ch = ch or _default_client()
    rows = await ch.query_all(PARTITION_IDS, params={"org": org, "ns": namespace, "model": model})
    scopes = {str(r["partition_id"]): str(r["scope"]) for r in rows}
    if not all(_HEX.fullmatch(i) for i in scopes):
        raise ValueError("loom.memory_vectors returned a partition id that is not hexadecimal")
    names = ("parts", "n", "estimate", "graph_bytes", "disk_bytes")
    out: dict[str, Any] = dict.fromkeys(names, 0)
    out["partition_rows"] = {}
    if not scopes:
        return out
    found = await ch.query_all(
        PARTS,
        params={
            "table": MEMORY_INDEX.index_name,
            "ids": sorted(scopes),
            "graph_rows": RESCORED_ROWS_PER_GRAPH,
        },
    )
    for r in found:
        for name in names:
            out[name] += int(r[name] or 0)
        out["partition_rows"][scopes[str(r["partition_id"])]] = int(r["n"] or 0)
    return out


def _key(row: dict[str, Any]) -> Key:
    return (
        str(row["scope_name"]),
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
        int(row["version"]),
    )


async def sample(
    org: str, namespace: str, *, model: str, vectors: int, ch: _CHClient | None = None
) -> list[Key]:
    """The keys of up to `vectors` stored vectors of the index."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "model": model}
    client = ch or _default_client()
    if vectors == 1:
        rows = await client.query_all(SAMPLE_ONE, params=params)
    else:
        rows = await client.query_all(SAMPLE, params={**params, "n": vectors})
    return [_key(r) for r in rows]


async def held_keys(
    org: str, namespace: str, *, model: str, keys: Sequence[Key], ch: _CHClient | None = None
) -> int:
    """How many of `keys` the index holds."""
    row = await (ch or _default_client()).query_one(
        HELD_KEYS, {"org": org, "ns": namespace, "model": model, "keys": list(keys)}
    )
    return int((row or {}).get("n") or 0)


def _distances(rows: list[dict[str, Any]]) -> dict[Key, float]:
    """Each row's key with its distance, in the rows' order."""
    return {_key(r): float(r["distance"]) for r in rows}


def _search_settings(candidate_list: int, seconds: int) -> dict[str, Any]:
    return {
        "vector_search_with_rescoring": 1,
        "hnsw_candidate_list_size_for_search": candidate_list,
        "max_execution_time": seconds,
    }


def _stored_params(org: str, namespace: str, model: str, of: Key) -> dict[str, Any]:
    scope, agent, user_id, session_id, memory_key, version = of
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "of_scope": scope,
        "of_agent": agent,
        "of_user": user_id,
        "of_session": session_id,
        "of_key": memory_key,
        "of_v": version,
    }


async def candidates_of_stored(
    org: str,
    namespace: str,
    *,
    model: str,
    of: Key,
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The `count` index rows of the stored vector's partition nearest to it, nearest
    first, each with its exact distance. The read has `seconds`."""
    with statement_timeout(seconds):
        return await (ch or _default_client()).query_all(
            CANDIDATES_OF_STORED,
            params={**_stored_params(org, namespace, model, of), "c": count},
            settings=_search_settings(candidate_list, seconds),
        )


async def nearest_keys(
    org: str,
    namespace: str,
    *,
    model: str,
    of: Key,
    count: int,
    candidate_list: int,
    seconds: int,
    keys: int,
    ch: _CHClient | None = None,
) -> dict[Key, float]:
    """The nearest `keys` rows among the `count` candidates of the stored vector of
    `of`, without the rows of its own key."""
    with statement_timeout(seconds):
        rows = await (ch or _default_client()).query_all(
            NEAREST_KEYS,
            params={**_stored_params(org, namespace, model, of), "c": count, "k": keys},
            settings=_search_settings(candidate_list, seconds),
        )
    return _distances(rows)


async def exact_neighbours(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    of: Key,
    count: int,
    ch: _CHClient | None = None,
) -> dict[Key, float]:
    """The keys of the `count` servable heads nearest to the stored vector of `of` in
    its scope by the exact scan, without its own key."""
    rows = await (ch or _default_client()).query_all(
        EXACT_NEIGHBOURS,
        params={**_stored_params(org, namespace, model, of), "dim": dim, "k": count},
        settings=SOURCE_SETTINGS,
    )
    return _distances(rows)


async def orphans(*, ch: _CHClient | None = None) -> list[tuple[str, str]]:
    """Every (org, namespace) that holds a row of the index table and no `method` row."""
    rows = await (ch or _default_client()).query_all(ORPHANS)
    return [(str(r["org"]), str(r["namespace"])) for r in rows]
