"""Reads and deletes over `loom.entity_edge_rows` (which row and value named each pair
of entities). The entity projection inserts the links in its own module.

A delete here is the mutation `ALTER TABLE … DELETE`, never a lightweight
`DELETE FROM`. The table carries the `by_fact` projection. The mutation writes each
part that holds a matching link again without it and builds that part's projection from
the links left, on every supported ClickHouse release. A lightweight delete keeps the
links in the part behind a mask, and ClickHouse 26.4 builds the projection of a masked
part with the masked links in it: a read by pair then answers a deleted link, and a
later delete that matches only masked links rewrites nothing. The mutation reads what
the lightweight delete reads under `lightweight_mutation_projection_mode = 'rebuild'`:
every column of each part that holds a matching link. Each statement waits for every
replica (`mutations_sync = 2`): its caller reads or writes the links next."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from itertools import combinations
from typing import Any

from server.core.ch_params import chunks

# (memory_id, content_sha256, entity_a, entity_b)
Link = tuple[str, str, str, str]
# (memory_id, content_sha256)
Value = tuple[str, str]


async def pairs_at(
    ch: Any, *, org: str, namespace: str, memory_id: str, content_sha256: str
) -> list[tuple[str, str]]:
    """The pairs linked to one value of one row."""
    rows = await ch.query_all(
        """
        SELECT DISTINCT entity_a, entity_b
        FROM loom.entity_edge_rows
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_id = {id:UUID} AND content_sha256 = {sha:String}
        SETTINGS select_sequential_consistency = 1
        """,
        params={"org": org, "ns": namespace, "id": memory_id, "sha": content_sha256},
    )
    return sorted((str(r["entity_a"]), str(r["entity_b"])) for r in rows)


async def delete_links(ch: Any, *, org: str, namespace: str, links: Sequence[Link]) -> None:
    """Delete `links`. Parameters only: a mutation with a subquery is refused on a
    replicated table."""
    for part in chunks(list(links)):
        await ch.execute(
            """
            ALTER TABLE loom.entity_edge_rows DELETE
            WHERE org = {org:String} AND namespace = {ns:String}
              AND memory_id IN {ids:Array(UUID)}
              AND (toString(memory_id), toString(content_sha256), entity_a, entity_b)
                  IN {links:Array(Tuple(String, String, String, String))}
            SETTINGS mutations_sync = 2
            """,
            params={
                "org": org,
                "ns": namespace,
                "ids": sorted({memory_id for memory_id, *_ in part}),
                "links": part,
            },
        )


def _lists(kept: Collection[str], named: Collection[str]) -> tuple[list[str], list[str]]:
    """One row's two entity lists as the statement binds them. A list inside the other
    keeps no pair the other does not, so it is left out: a row's entities rarely change
    between the two reads, and they are bound once."""
    first, second = set(kept), set(named)
    if second <= first:
        return sorted(first), []
    if first <= second:
        return [], sorted(second)
    return sorted(first), sorted(second)


def pairs_outside(
    entities: Collection[str], kept: Collection[str], named: Collection[str]
) -> list[tuple[str, str]]:
    """The pairs of `entities` (entity_a < entity_b, as a link stores them) whose link
    `delete_links_outside` matches for a row with the lists `kept` and `named`: the two
    are in neither list together. With two empty lists, every pair."""
    first, second = set(kept), set(named)
    return [
        pair
        for pair in combinations(sorted(set(entities)), 2)
        if not first.issuperset(pair) and not second.issuperset(pair)
    ]


async def delete_links_outside(
    ch: Any,
    *,
    org: str,
    namespace: str,
    values: Sequence[Value],
    kept: Mapping[str, Collection[str]],
    named: Mapping[str, Collection[str]],
) -> None:
    """Delete the links of `values` to every pair their row does not name: a link stays
    when both its entities are in the row's `kept` list or both are in its `named` list
    (memory_id -> entities; a drop reads the row twice and deletes what neither read
    keeps). A link of another value, another row or another namespace is not matched.

    The statement names rows and values, not links, because a delete is a mutation that
    rewrites every part holding a matching row, with its `by_fact` projection: a drop of
    hundreds of rows is one mutation where a list of its links is one per parameter
    batch. A link written to one of `values` after the caller read them is matched like
    the ones it read (`pairs_outside` names the pairs it can be of). Each statement that
    names a row's values names that row's entities. Parameters only: a mutation with a
    subquery is refused on a replicated table."""
    by_row: dict[str, list[str]] = {}
    for memory_id, sha in values:
        by_row.setdefault(memory_id, []).append(sha)
    rows = []
    for memory_id, shas in sorted(by_row.items()):
        first, second = _lists(kept.get(memory_id, ()), named.get(memory_id, ()))
        row_kept = [(memory_id, entity) for entity in first]
        row_named = [(memory_id, entity) for entity in second]
        # A row revised often holds more values than one parameter carries: they go in
        # slices, each with the row's entities.
        for row_values in chunks([(memory_id, sha) for sha in sorted(set(shas))]):
            rows.append((row_values, row_kept, row_named))
    # A chunk is measured whole, so its three lists each fit one parameter. A full slice
    # goes alone with its row's entities, which are at most 24 names of 256 characters.
    for part in chunks(rows):
        await ch.execute(
            """
            ALTER TABLE loom.entity_edge_rows DELETE
            WHERE org = {org:String} AND namespace = {ns:String}
              AND memory_id IN {ids:Array(UUID)}
              AND (toString(memory_id), toString(content_sha256))
                  IN {values:Array(Tuple(String, String))}
              AND NOT ((toString(memory_id), entity_a) IN {kept:Array(Tuple(String, String))}
                   AND (toString(memory_id), entity_b) IN {kept:Array(Tuple(String, String))})
              AND NOT ((toString(memory_id), entity_a) IN {named:Array(Tuple(String, String))}
                   AND (toString(memory_id), entity_b) IN {named:Array(Tuple(String, String))})
            SETTINGS mutations_sync = 2
            """,
            params={
                "org": org,
                "ns": namespace,
                "ids": [row_values[0][0] for row_values, _, _ in part],
                "values": [value for row_values, _, _ in part for value in row_values],
                "kept": [pair for _, row_kept, _ in part for pair in row_kept],
                "named": [pair for _, _, row_named in part for pair in row_named],
            },
        )
