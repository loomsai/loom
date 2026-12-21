"""The reads behind `namespace.tune`: which agents write a namespace and which of them
through extraction, how its keys are laid out, which plain tags and relation verbs it
uses and their spellings, the entities the most rows state facts about, and the rows a
draft cites.

Every statement filters on (org, namespace), the prefix of each table's sort key, and
reads no value. A read of `loom.memory` rows takes the caller's read `scope`, and so
does the test of whether a link row's memory row is live, which every read of the entity
graph's tables passes through. A tag, key or entity the caller names is bound, never
formatted into SQL.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.delete_marks import TRACE_BODY_SQL
from server.memory.domain.temporal_sql import GRAPH_HOLDER_SQL, TYPE_HOLDER_SQL

_LIVE = (
    "FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String} "
    "AND tombstoned_at IS NULL"
)
_IDENTITY = "agent, user_id, session_id, memory_key"


def _held_value(rows: str, holder: str, scope_sql: str) -> str:
    """A link row whose `(memory_id, content_sha256)` a row passing `holder` holds now: a
    graph holder (`GRAPH_HOLDER_SQL`, the test the facts reads count a row's triples by),
    or for a type row `TYPE_HOLDER_SQL`, the test the type read counts by. The read of
    `loom.memory` is narrowed to the rows `rows` selects (`memory_id`s) and `scope_sql`,
    a `scope_and` clause."""
    return (
        "(memory_id, content_sha256) IN (SELECT memory_id, content_sha256 FROM loom.memory "
        f"FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {holder} "
        f"AND memory_id IN ({rows}){scope_sql})"
    )


_STATED = (
    "SELECT memory_id FROM loom.entity_triple_rows WHERE org = {org:String} "
    "AND namespace = {ns:String} AND NOT inferred"
)
_TYPED = (
    "SELECT memory_id FROM loom.entity_type_rows WHERE org = {org:String} "
    "AND namespace = {ns:String} AND entity_type IN {types:Array(String)}"
)
_STATING = (
    "SELECT memory_id FROM loom.entity_triple_rows WHERE org = {org:String} "
    "AND namespace = {ns:String} AND (subject IN {ents:Array(String)} "
    "OR object IN {ents:Array(String)})"
)
# Spellings of one name a category draft names.
MAX_SPELLINGS = 20  # not a setting: bounds one draft's text
# Past this many rows read a graph read throws, and its section is named in `skipped`.
# Each scans the namespace's live `loom.memory` rows (the type sample twice) and its triple
# rows twice: `memory_id` is outside `loom.memory`'s sort key, and its bloom filter passes
# nearly every granule once one row in a hundred states a triple. Where one row in ten
# does, the type sample stops near 2,000,000 live rows and the verb count near 3,500,000;
# where every row states two, near 700,000 and 1,000,000.
# ponytail: a triple row carries its memory row's sort key (agent, session_id,
# memory_key), but a link stored before those columns reads them empty until the relink
# sweep keys it; reads by key behind that sweep's gate, as the pair walk takes, would
# follow the rows that state a triple instead of the namespace.
GRAPH_ROWS_READ = 5_000_000
_CAPPED = {"max_rows_to_read": GRAPH_ROWS_READ, "read_overflow_mode": "throw"}


async def writing_agents(
    org: str, namespace: str, *, scope: ReadFilters, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """(agent, rows, total): the agents that wrote the namespace's live rows, most rows
    first; `total` counts every one, past the limit."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    return await (ch or _default_client()).query_all(
        f"""
        SELECT agent, count() AS rows, count() OVER () AS total {_LIVE}{scope_and(scope, params)}
        GROUP BY agent ORDER BY rows DESC, agent LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# The source trace memory.set_from_messages stamps on the rows its extraction writes.
EXTRACTION_TRACE = "pipeline:set_from_messages"


async def extraction_writers(
    org: str, namespace: str, *, scope: ReadFilters, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """(agent, rows, total, total_rows): the agents whose live rows memory.set_from_messages'
    extraction wrote, most rows first; `total` counts every such agent and `total_rows`
    every such row, past the limit."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "trace": EXTRACTION_TRACE,
        "lim": int(limit),
    }
    return await (ch or _default_client()).query_all(
        f"""
        SELECT agent, count() AS rows, count() OVER () AS total,
               sum(count()) OVER () AS total_rows {_LIVE}
          AND startsWith({TRACE_BODY_SQL}, {{trace:String}}){scope_and(scope, params)}
        GROUP BY agent ORDER BY rows DESC, agent LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def written_by_extraction(
    org: str,
    namespace: str,
    identities: Sequence[tuple[str, str, str, str]],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The rows among `identities` (agent, user_id, session_id, memory_key) whose live
    version memory.set_from_messages' extraction wrote."""
    if not identities:
        return []
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "trace": EXTRACTION_TRACE,
        "ids": [tuple(i) for i in identities],
        "lim": len(identities),
    }
    return await (ch or _default_client()).query_all(
        f"""
        SELECT {_IDENTITY} {_LIVE}
          AND startsWith({TRACE_BODY_SQL}, {{trace:String}})
          AND ({_IDENTITY}) IN {{ids:Array(Tuple(String, String, String, String))}}
          {scope_and(scope, params)}
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def key_prefixes(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    min_rows: int,
    name_pattern: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """(prefix, rows): the first path segment of the live rows' keys that have a path,
    holding at least `min_rows` rows and matching `name_pattern`, most rows first. A
    key with no `/` has no prefix. The filters run before the limit, so a guide is
    compared with every prefix that could be drafted, not only the most used."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "min": int(min_rows),
        "pattern": name_pattern,
        "lim": int(limit),
    }
    return await (ch or _default_client()).query_all(
        f"""
        SELECT splitByChar('/', memory_key)[1] AS prefix, count() AS rows
        {_LIVE} AND position(memory_key, '/') > 0{scope_and(scope, params)}
        GROUP BY prefix
        HAVING rows >= {{min:UInt32}} AND match(prefix, {{pattern:String}})
        ORDER BY rows DESC, prefix LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def plain_tags(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    min_rows: int,
    name_pattern: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """(tag, rows): the live rows' tags that match `name_pattern` and are on at least
    `min_rows` rows, most rows first. The filters run before the limit, so a plain tag
    is found however many provenance tags rank above it."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "min": int(min_rows),
        "pattern": name_pattern,
        "lim": int(limit),
    }
    return await (ch or _default_client()).query_all(
        f"""
        SELECT tag, count() AS rows
        FROM (SELECT arrayJoin(tags) AS tag {_LIVE}{scope_and(scope, params)})
        GROUP BY tag
        HAVING rows >= {{min:UInt32}} AND match(tag, {{pattern:String}})
        ORDER BY rows DESC, tag LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def tag_spellings(
    org: str,
    namespace: str,
    names: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """(tag, rows): every spelling of `names` (lowercase) on live rows, however few rows
    carry it, up to `MAX_SPELLINGS` per name."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "names": list(names),
        "per": MAX_SPELLINGS,
    }
    return await (ch or _default_client()).query_all(
        f"""
        SELECT tag, count() AS rows
        FROM (SELECT arrayJoin(tags) AS tag {_LIVE}{scope_and(scope, params)})
        WHERE lower(tag) IN {{names:Array(String)}}
        GROUP BY tag ORDER BY rows DESC, tag
        LIMIT {{per:UInt32}} BY lower(tag)
        """,
        params=params,
    )


async def tagged_rows(
    org: str,
    namespace: str,
    tag: str,
    *,
    scope: ReadFilters,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The newest live rows carrying `tag`, by identity: the rows a category would hold."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "tag": tag, "lim": int(limit)}
    return await (ch or _default_client()).query_all(
        f"""
        SELECT {_IDENTITY} {_LIVE} AND has(tags, {{tag:String}}){scope_and(scope, params)}
        ORDER BY updated_at DESC, {_IDENTITY} LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def tagged_in_other_categories(
    org: str, namespace: str, tag: str, *, scope: ReadFilters, ch: _CHClient | None = None
) -> int:
    """How many live rows with `tag` are already filed under some category."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "tag": tag}
    row = await (ch or _default_client()).query_one(
        f"""
        SELECT count() AS rows
        FROM (SELECT memory_key {_LIVE} AND has(tags, {{tag:String}}){scope_and(scope, params)})
             AS m
        WHERE m.memory_key IN (
            SELECT memory_key FROM loom.memory_categories FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND tombstoned_at IS NULL)
        """,
        params=params,
    )
    return int(row["rows"]) if row else 0


async def relation_verbs(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    min_rows: int,
    name_pattern: str,
    per: int,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """(relation, memories, triples, sample_ids): the relations of the triples the
    namespace's rows state in their current values, while a row may hold graph facts, each
    on at least `min_rows` memories and `min_rows` distinct (subject, object) pairs and
    matching `name_pattern`, most memories first, with up to `per` of its rows' ids.
    Inferred triples are not counted. The count holds only ids and hashes;
    `row_identities` reads the identities of the samples a caller cites."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "min": int(min_rows),
        "pattern": name_pattern,
        "per": int(per),
        "lim": int(limit),
    }
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT relation, uniqExact(memory_id) AS memories,
               uniqExact(subject, object) AS triples,
               groupUniqArray({{per:UInt32}})(memory_id) AS sample_ids
        FROM loom.entity_triple_rows
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND NOT inferred
          AND {_held_value(_STATED, GRAPH_HOLDER_SQL, scope_and(scope, params))}
        GROUP BY relation
        HAVING memories >= {{min:UInt32}} AND triples >= {{min:UInt32}}
           AND match(relation, {{pattern:String}})
        ORDER BY memories DESC, relation LIMIT {{lim:UInt32}}
        """,
        params=params,
        settings=_CAPPED,
    )
    return [{**r, "sample_ids": [str(i) for i in r["sample_ids"]]} for r in rows]


async def row_identities(
    org: str,
    namespace: str,
    ids: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[str, tuple[str, str, str, str]]:
    """memory_id -> (agent, user_id, session_id, memory_key) of the rows `ids` names in
    the caller's read scope; a caller sends the samples it cites, at most a few hundred."""
    if not ids:
        return {}
    unique = sorted(set(ids))
    params: dict[str, Any] = {"org": org, "ns": namespace, "ids": unique, "lim": len(unique)}
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT toString(memory_id) AS id, {_IDENTITY} FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_id IN {{ids:Array(UUID)}} {scope_and(scope, params)}
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return {
        str(r["id"]): (
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        )
        for r in rows
    }


async def untyped_entities(
    org: str,
    namespace: str,
    types: Sequence[str],
    *,
    scope: ReadFilters,
    limit: int,
    ch: _CHClient | None = None,
) -> list[str]:
    """The entities the most rows state a fact about (the subject or object of a stated
    triple, of a row the facts reads count) that no row the type read counts labels with
    one of `types`, most rows first, up to `limit`. Not the co-occurrence edges: a delete
    ends none of its row's edges, and they also join a fact's topics and files, which
    extraction never types."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "types": list(types), "lim": int(limit)}
    held = scope_and(scope, params)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT entity, uniqExact(memory_id) AS d FROM (
            SELECT arrayJoin([subject, object]) AS entity, memory_id
            FROM loom.entity_triple_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND NOT inferred
              AND {_held_value(_STATED, GRAPH_HOLDER_SQL, held)})
        WHERE entity NOT IN (
            SELECT entity FROM loom.entity_type_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND entity_type IN {{types:Array(String)}}
              AND {_held_value(_TYPED, TYPE_HOLDER_SQL, held)})
        GROUP BY entity ORDER BY d DESC, entity LIMIT {{lim:UInt32}}
        """,
        params=params,
        settings=_CAPPED,
    )
    return [str(r["entity"]) for r in rows]


async def relation_profiles(
    org: str,
    namespace: str,
    entities: Sequence[str],
    *,
    scope: ReadFilters,
    name_pattern: str,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """(entity, relation, role, n): the three relations matching `name_pattern` each of
    `entities` takes part in most often in the triples the rows the facts reads count
    state, `role` being `subject` or `object`. The filter runs before the limit. A triple
    counts once however many unmerged copies of its link there are."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "ents": list(entities),
        "pattern": name_pattern,
    }
    return await (ch or _default_client()).query_all(
        f"""
        SELECT side.1 AS entity, relation, side.2 AS role, uniqExact(memory_id, side.3) AS n
        FROM (
            SELECT arrayJoin([(subject, 'subject', object), (object, 'object', subject)]) AS side,
                   relation, memory_id
            FROM loom.entity_triple_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND NOT inferred
              AND (subject IN {{ents:Array(String)}} OR object IN {{ents:Array(String)}})
              AND match(relation, {{pattern:String}})
              AND {_held_value(_STATING, GRAPH_HOLDER_SQL, scope_and(scope, params))})
        WHERE side.1 IN {{ents:Array(String)}}
        GROUP BY entity, relation, role
        ORDER BY entity, n DESC, relation, role LIMIT 3 BY entity
        """,
        params=params,
        settings=_CAPPED,
    )
