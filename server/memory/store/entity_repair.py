"""Statements of the one-time pass's repair (`server.memory.app.entity_redecide`): the
join history it judges link rows against, the link rows of a page of values with their
endpoints' hashes, the text of those values, the residue walk over `loom.memory`, the
synchronous delete of the old link rows, and the checks and counts around them.

A repair group is the names a namespace's stored joins connect: every join version of
`loom.entity_canonical_map` written by the pass's start (`t0`) and still stored, older
versions included, read without FINAL. Each page statement builds that set of names
itself (`pair_names`), so no statement binds a name list however large the groups are.

An endpoint is named by `cityHash64(org, namespace, toString(memory_id), content_sha256,
<endpoint>)`, computed by ClickHouse when the link is read and again in the delete: a
mutation's parameters travel in the URL, and nothing bounds a stored name's length."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import governance_journal
from server.core.ch_names import split_table
from server.core.ch_params import chunks, chunks_multi, rendered_width
from server.core.ch_writes import async_insert_settings
from server.core.repo_base import _CHClient, query_all_sliced
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.store.graph_relink import past_sql
from server.memory.store.sql import ROW_KEY

# A memory id before every other: the first page of a link table reads from it.
FIRST_ID: Final = "00000000-0000-0000-0000-000000000000"


@dataclass(frozen=True, slots=True)
class LinkTable:
    """A row-link table the repair rewrites: its two endpoint columns, the aggregate
    table its facts are counted in, the table that names each fact's memory key, and
    the columns that name a fact."""

    name: str
    ends: tuple[str, str]
    facts: str
    memories: str
    fact: tuple[str, ...]


EDGES: Final = LinkTable(
    "loom.entity_edge_rows",
    ("entity_a", "entity_b"),
    "loom.entity_edges",
    "loom.entity_edge_memories",
    ("entity_a", "entity_b"),
)
TRIPLES: Final = LinkTable(
    "loom.entity_triple_rows",
    ("subject", "object"),
    "loom.entity_triples",
    "loom.entity_triple_memories",
    ("subject", "relation", "object"),
)

# The stored join versions a repair group is built from.
_PAIRS = """org = {org:String} AND namespace = {ns:String}
      AND mention_text != canonical_text AND tombstoned_at IS NULL
      AND version <= {t0:UInt64}"""
# Every name of every repair group of the namespace, one set per statement.
_PAIR_NAMES = f"""WITH pair_names AS (
    SELECT arrayJoin([mention_text, canonical_text]) FROM loom.entity_canonical_map
    WHERE {_PAIRS})"""


async def clock_ns(ch: _CHClient) -> int:
    """ClickHouse's clock in nanoseconds: the clock of a map row's `version` default and
    of `loom.memory.version`."""
    row = await ch.query_one("SELECT toUnixTimestamp64Nano(now64(9)) AS t")
    return int((row or {}).get("t") or 0)


async def repair_pairs(
    ch: _CHClient, *, org: str, namespace: str, t0: int
) -> list[tuple[str, str]]:
    """Every (mention, canonical) join the namespace's map stored by `t0` and still holds
    a version of."""
    rows = await ch.query_all(
        f"""
        SELECT mention_text, canonical_text FROM loom.entity_canonical_map
        WHERE {_PAIRS}
        GROUP BY mention_text, canonical_text
        """,
        params={"org": org, "ns": namespace, "t0": t0},
    )
    return [(str(r["mention_text"]), str(r["canonical_text"])) for r in rows]


async def page_ids(
    ch: _CHClient, table: LinkTable, *, org: str, namespace: str, t0: int, after: str, limit: int
) -> list[str]:
    """The next `limit` memory ids past `after` with a link row naming a repair group's
    name. Grouped in sort-key order, so the read stops once it has them."""
    a, b = table.ends
    rows = await ch.query_all(
        f"""
        {_PAIR_NAMES}
        SELECT toString(memory_id) AS id FROM {table.name}
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND memory_id > {{after:UUID}}
          AND ({a} IN pair_names OR {b} IN pair_names)
        GROUP BY memory_id ORDER BY memory_id
        LIMIT {{limit:UInt32}}
        SETTINGS optimize_aggregation_in_order = 1
        """,
        params={"org": org, "ns": namespace, "t0": t0, "after": after, "limit": limit},
    )
    return [str(r["id"]) for r in rows]


async def link_rows(
    ch: _CHClient, table: LinkTable, *, org: str, namespace: str, ids: Sequence[str]
) -> list[dict[str, Any]]:
    """Every link row of the values of `ids`: its columns, the value's `id` and `sha`,
    and each endpoint's hash (`end_a`, `end_b`)."""
    a, b = table.ends
    triple = ", relation, inferred" if table is TRIPLES else ""
    return await ch.query_all(
        f"""
        SELECT toString(memory_id) AS id, toString(content_sha256) AS sha, user_id, agent,
               session_id, memory_key, {a}, {b}{triple},
               cityHash64(org, namespace, toString(memory_id), content_sha256, {a}) AS end_a,
               cityHash64(org, namespace, toString(memory_id), content_sha256, {b}) AS end_b
        FROM {table.name} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_id IN {{ids:Array(UUID)}}
        """,
        params={"org": org, "ns": namespace, "ids": list(ids)},
    )


# The first stored version of each value: its text, confidence and validity, and when it
# was written.
_TEXTS = """
    SELECT toString(memory_id) AS id, toString(content_sha256) AS sha, value,
           confidence, valid_at, valid_to, temporal_anchor, version
    FROM loom.memory_versions
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {where}
      AND (toString(memory_id), toString(content_sha256))
          IN {{values:Array(Tuple(String, String))}}
    ORDER BY version
    LIMIT 1 BY memory_id, content_sha256
    """


async def value_texts(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    values: Sequence[tuple[tuple[str, str, str, str], str, str]],
) -> dict[tuple[str, str], dict[str, Any]]:
    """The first stored version of each of `values` ((agent, user_id, session_id,
    memory_key) of its row, memory id, content hash), by (memory id, content hash):
    primary-key ranges of `loom.memory_versions` by the rows' keys. A value its link
    names under no key or another user's (a link the relink worker has not keyed) is then
    read by its id, through the `memory_id_skip` index."""
    by_row: dict[tuple[str, str, str, str], list[tuple[str, str]]] = {}
    for key, memory_id, sha in values:
        by_row.setdefault(key, []).append((memory_id, sha))

    def widths(key: tuple[str, str, str, str]) -> tuple[int, int]:
        return rendered_width(key), sum(map(rendered_width, by_row[key]))

    found: dict[tuple[str, str], dict[str, Any]] = {}

    async def read(where: str, **params: Any) -> None:
        sql = _TEXTS.format(where=where)
        for r in await ch.query_all(sql, params={"org": org, "ns": namespace, **params}):
            found[(str(r["id"]), str(r["sha"]))] = r

    by_key = (
        "(agent, user_id, session_id, memory_key)"
        " IN {keys:Array(Tuple(String, String, String, String))}"
    )
    for keys in chunks_multi(sorted(by_row), widths=widths):
        await read(by_key, keys=keys, values=[v for key in keys for v in by_row[key]])
    missing = sorted({(mid, sha) for _key, mid, sha in values} - set(found))
    for unkeyed in chunks(missing):
        ids = sorted({mid for mid, _sha in unkeyed})
        await read("memory_id IN {ids:Array(UUID)}", ids=ids, values=unkeyed)
    return found


async def observations(
    ch: _CHClient, table: LinkTable, *, org: str, namespace: str, facts: Sequence[tuple[str, ...]]
) -> dict[tuple[str, ...], list[dict[str, Any]]]:
    """Each aggregate row of the `facts` (a link's names: (entity_a, entity_b), or
    (subject, relation, object)): its interval, the close that ended it, when it was
    seen (`seen`, to the microsecond for a triple), its weight, the restore whose marker
    it is ('' for none) and, for a triple, its confidence and the adapter that wrote it.
    A close still queued reads as made."""
    names, types = ", ".join(table.fact), ", ".join(["String"] * len(table.fact))
    closed_by, seen, written_by = (
        ("closed_by", "last_seen", "")
        if table is EDGES
        else ("'' AS closed_by", "seen_at", ", confidence, adapter_name")
    )
    found: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for part in chunks(list(facts)):
        rows = await ch.query_all(
            f"""
            SELECT {names}, valid_from, valid_to, invalid_at, {closed_by}, last_seen,
                   {seen} AS seen, co_occur, restore_id{written_by}
            FROM {table.facts}
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND ({names}) IN {{facts:Array(Tuple({types}))}}
            SETTINGS apply_mutations_on_fly = 1
            """,
            params={"org": org, "ns": namespace, "facts": part},
        )
        for r in rows:
            found.setdefault(tuple(str(r[c]) for c in table.fact), []).append(r)
    return found


async def type_rows(
    ch: _CHClient, *, org: str, namespace: str, names: Sequence[str], ids: Sequence[str]
) -> list[dict[str, Any]]:
    """The type votes the rows `ids` gave the entities `names`, each value named by its
    `id` and `sha`. The names are bound a slice at a time: nothing bounds their length."""
    if not ids:
        return []
    return await query_all_sliced(
        ch,
        """
        SELECT entity, entity_type, toString(memory_id) AS id, user_id,
               toString(content_sha256) AS sha, agent, session_id, memory_key
        FROM loom.entity_type_rows FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND entity IN {names:Array(String)} AND memory_id IN {ids:Array(UUID)}
        """,
        {"org": org, "ns": namespace, "names": list(names), "ids": list(ids)},
        "names",
    )


async def residue_keys(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    t0: int,
    after: Sequence[str],
    limit: int,
) -> list[tuple[str, str, str, str]]:
    """The next `limit` memory sort keys past `after` with a stored version whose
    entities hold a repair group's name (the groups of the joins stored by `t0`), in
    `loom.memory`'s key order. Any version: a write after `t0` that carries a row's
    names forward (a touch, an expiry's demote) replaces the older version at the next
    merge, and its head is still residue. Grouped in key order, so a page stops near its
    last key when the parts are key-ordered."""
    past = ""
    params: dict[str, Any] = {"org": org, "ns": namespace, "t0": t0, "limit": limit}
    if after:
        past = f"AND ({past_sql(ROW_KEY.split(', '))})"
        params.update({f"after_{i}": value for i, value in enumerate(after)})
    rows = await ch.query_all(
        f"""
        {_PAIR_NAMES}
        SELECT {ROW_KEY} FROM loom.memory
        WHERE org = {{org:String}} AND namespace = {{ns:String}} {past}
          AND arrayExists(e -> e IN pair_names, entities)
        GROUP BY {ROW_KEY}
        ORDER BY {ROW_KEY}
        LIMIT {{limit:UInt32}}
        SETTINGS optimize_aggregation_in_order = 1
        """,
        params=params,
    )
    return [
        (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"]))
        for r in rows
    ]


async def residue_heads(
    ch: _CHClient, *, org: str, namespace: str, keys: Sequence[tuple[str, str, str, str]]
) -> list[tuple[str, list[str]]]:
    """The value and entities of each of `keys`' heads that search serves: not deleted,
    of a served status. Only sort-key columns before FINAL, so it merges their granules
    alone."""
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT value, entities FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND ({ROW_KEY}) IN {{keys:Array(Tuple(String, String, String, String))}}
        WHERE tombstoned_at IS NULL AND {served_status_sql()}
        """,
        {"org": org, "ns": namespace, "keys": list(keys)},
        "keys",
    )
    return [(str(r["value"]), [str(e) for e in r["entities"]]) for r in rows]


async def insert_rederived(
    ch: _CHClient,
    table: LinkTable,
    *,
    links: list[dict[str, Any]],
    facts: list[dict[str, Any]],
    memories: list[dict[str, Any]],
) -> None:
    """Insert re-derived link rows, then their facts and memory-key rows, each waited for
    and with no deduplication token: a link lands before the fact it counts, as the
    entity projection writes them."""
    if links:
        await ch.insert(table.name, links, settings=async_insert_settings())
    await asyncio.gather(
        *(
            ch.insert(name, rows, settings=async_insert_settings())
            for name, rows in ((table.facts, facts), (table.memories, memories))
            if rows
        )
    )


# The old link rows whose endpoint a repair re-derived: a full mutation, not a
# lightweight delete, as `edge_row_links.delete_links` (the tables carry the `by_fact`
# projection). Each waits for every replica: the cursor is saved once it returns.
_DELETE_ENDS = {
    EDGES.name: """
        ALTER TABLE loom.entity_edge_rows DELETE
        WHERE (org, namespace) IN {scopes:Array(Tuple(String, String))}
          AND (cityHash64(org, namespace, toString(memory_id), content_sha256, entity_a)
                   IN {ends:Array(UInt64)}
               OR cityHash64(org, namespace, toString(memory_id), content_sha256, entity_b)
                   IN {ends:Array(UInt64)})
        SETTINGS mutations_sync = 2
        """,
    TRIPLES.name: """
        ALTER TABLE loom.entity_triple_rows DELETE
        WHERE (org, namespace) IN {scopes:Array(Tuple(String, String))}
          AND (cityHash64(org, namespace, toString(memory_id), content_sha256, subject)
                   IN {ends:Array(UInt64)}
               OR cityHash64(org, namespace, toString(memory_id), content_sha256, object)
                   IN {ends:Array(UInt64)})
        SETTINGS mutations_sync = 2
        """,
}


async def delete_ends(
    ch: _CHClient,
    table: LinkTable,
    *,
    scopes: Sequence[tuple[str, str]],
    ends: Sequence[int],
) -> None:
    """Delete the link rows of `table` in `scopes` that hold an endpoint of `ends`."""
    with governance_journal.not_journalled("store.derived"):
        await ch.execute(
            _DELETE_ENDS[table.name], params={"scopes": list(scopes), "ends": list(ends)}
        )


_UNFINISHED = """
SELECT count() AS n, anyIf(latest_fail_reason, latest_fail_reason != '') AS reason
FROM system.mutations
WHERE database = {db:String} AND table IN {tables:Array(String)} AND is_done = 0
"""


async def link_mutations(ch: _CHClient) -> tuple[int, str]:
    """How many mutations of the link tables are unfinished (a flush that timed out, an
    erasure's), and the reason one of them last failed ('' for none)."""
    db = split_table(EDGES.name)[0]
    tables = [split_table(t.name)[1] for t in (EDGES, TRIPLES)]
    row = await ch.query_one(_UNFINISHED, params={"db": db, "tables": tables})
    row = row or {}
    return int(row.get("n") or 0), str(row.get("reason") or "")


async def sweep_counts(ch: _CHClient, *, org: str, namespace: str) -> tuple[int, int]:
    """The namespace's separated pairs (one row per entry) and its spelling-variant
    groups (the canonicals of its live `variant` joins), from the stored rows, so they
    are exact after a crash or a second runner."""
    row = await ch.query_one(
        """
        SELECT
          (SELECT count() FROM loom.entity_decisions FINAL
           WHERE org = {org:String} AND namespace = {ns:String}
             AND kind = 'upgrade_separated' AND name = entity) AS healed,
          (SELECT uniqExact(canonical_text) FROM loom.entity_canonical_map FINAL
           WHERE org = {org:String} AND namespace = {ns:String}
             AND strategy = 'variant' AND tombstoned_at IS NULL) AS variant_groups
        """,
        params={"org": org, "ns": namespace},
    )
    row = row or {}
    return int(row.get("healed") or 0), int(row.get("variant_groups") or 0)
