"""The statements `facts.list` and `facts.related` read relations with.

`loom.entity_triples` is plain MergeTree: every observation is its own row (`co_occur`
1 an insert; the engine never collapses them), so a relation's total is `sum()` over its
rows at read time, and the interval test applies to the raw rows before the sum:
`valid_from` and `valid_to` vary from row to row.

Under the support test (`supported`, `store.graph_support`) a relation is served only
while a live row's current value states it, tested before the rank. A relation stored
only as facet edges has no row and is served on its interval (`RELATIONS`). Each read
tests a window of its strongest candidates first (`list_statements`,
`related_statements`)."""

from __future__ import annotations

from collections.abc import Sequence

from server.memory.store.fact_graph import STRONGEST_PROVENANCE_SQL
from server.memory.store.graph_support import (
    RELATIONS,
    SOURCE_KEYS,
    WINDOW,
    followed_sql,
    support_sql,
)

# The candidates an unfiltered `facts.list` tests before it answers with what it found,
# in multiples of the page.
SCAN = 50  # not a setting: the bound of a read whose exact form reads the namespace's links

_TRIPLE = ("subject", "relation", "object")
_LISTED = (*_TRIPLE, "co_occur", "last_seen", "provenance_tier")
_COUNTS = ("open_rows", "ended_rows")
# What the support test asks of a relation beside its name: whether it is stored only
# as facet edges and, at a past time, how many of its observations in the read's
# interval have no recorded end, and how many have one.
_FACET_ONLY = """,
            countIf(provenance != 'facet') = 0 AS facet_only"""
_INTERVAL_COUNTS = """,
            countIf(valid_to IS NULL) AS open_rows,
            countIf(valid_to IS NOT NULL) AS ended_rows"""
_LIST_ORDER = {
    "co_occur": "co_occur DESC, last_seen DESC",
    "recency": "last_seen DESC, co_occur DESC",
}


def interval_sql(*, past: bool) -> str:
    """A relation's own interval test, on its raw rows: half-open, so a relation whose
    end is the read's second is outside. `past` reads at `{as_of:DateTime}`."""
    if past:
        return (
            "(valid_from IS NULL OR valid_from <= {as_of:DateTime}) "
            "AND (valid_to IS NULL OR valid_to > {as_of:DateTime})"
        )
    return "(valid_to IS NULL OR valid_to > now())"


def _tested(*, past: bool) -> tuple[str, list[str]]:
    """(the columns the support test adds to a read's candidates, their names)."""
    if past:
        return _FACET_ONLY + _INTERVAL_COUNTS, ["facet_only", *_COUNTS]
    return _FACET_ONLY, ["facet_only"]


def list_sql(
    where: Sequence[str],
    *,
    having: str,
    sort_by: str,
    supported: bool = False,
    past: bool = False,
    scan: int = 0,
) -> str:
    """One page of `facts.list`: the relations `where` keeps (predicates over the raw
    rows, the interval test among them), summed, `having` applied to the sums, in the
    order `sort_by` names, at most `{lim:UInt32}`.

    `supported`: only the relations a row stands behind, each with `source_keys`: the
    keys of the rows that hold it now, or with `past` of the rows that stated it.
    Tested before the rank, so the page is exact. `scan`, with `supported`: only the
    first `lim * scan` candidates in rank order are tested. Each row then has `ok`
    (supported) and `short`: more candidates lie past the tested ones and fewer than
    `lim` of those are supported, so the rows are no page. A short read returns its
    first candidate, supported or not, to carry the mark.

    The min-co-occur test is in `having` and names the alias: in WHERE `co_occur` would
    resolve to the aggregate (ILLEGAL_AGGREGATION), and so would a repeated
    `sum(co_occur)`. The tier is not `AS provenance`: with a provenance filter in WHERE
    the analyzer resolves that alias into the aggregate (code 184)."""
    extra, names = _tested(past=past) if supported else ("", [])
    order = _LIST_ORDER[sort_by]
    candidates = f"""
        SELECT
            subject, relation, object,
            sum(co_occur) AS co_occur,
            max(last_seen) AS last_seen,
            -- The strongest tier behind the aggregated triple.
            {STRONGEST_PROVENANCE_SQL} AS provenance_tier{extra}
        FROM loom.entity_triples
        WHERE {" AND ".join(where)}
        GROUP BY subject, relation, object
        {having}"""
    if not supported:
        return f"""{candidates}
        ORDER BY {order}
        LIMIT {{lim:UInt32}}
    """
    # Ties are broken by name, so the window and the page agree on one order.
    order += ", subject, relation, object"
    columns = [*_LISTED, *names]
    keys = "stated_keys" if past else "held_keys"
    followed = followed_sql(past=past, fact=RELATIONS)
    listed = ", ".join(f"t.{column} AS {column}" for column in (*_LISTED, "facet_only"))
    join = f"""LEFT JOIN backed AS b
        ON b.subject = t.subject AND b.relation = t.relation AND b.object = t.object
    ORDER BY {"rn" if scan else order}"""
    if not scan:
        return f"""{support_sql(candidates, columns, fact=RELATIONS, past=past)}
    SELECT {listed}, b.{keys} AS source_keys
    FROM (
        SELECT * FROM reached
        WHERE {followed}
        ORDER BY {order}
        LIMIT {{lim:UInt32}}
    ) AS t
    {join}
    """
    window = f"{{lim:UInt32}} * {scan}"
    reached = f"""
        SELECT {", ".join(columns)}, rn, more
        FROM (
            SELECT *,
                   row_number() OVER (ORDER BY {order}) AS rn,
                   count() OVER () > {window} AS more
            FROM ({candidates}
                ORDER BY {order}
                LIMIT {window} + 1
            )
        )
        WHERE rn <= {window}"""
    return f"""{support_sql(reached, [*columns, "rn", "more"], fact=RELATIONS, past=past)}
    SELECT {listed}, b.{keys} AS source_keys, t.ok AS ok, t.short AS short, t.rn AS rn
    FROM (
        SELECT * FROM (
            SELECT *,
                   countIf(ok) OVER () AS held_rows,
                   more AND held_rows < {{lim:UInt32}} AS short
            FROM (SELECT *, {followed} AS ok FROM reached)
        )
        WHERE ok OR (short AND rn = 1)
        ORDER BY rn
        LIMIT {{lim:UInt32}}
    ) AS t
    {join}
    """


def list_statements(
    where: Sequence[str], *, having: str, sort_by: str, past: bool, named: bool
) -> tuple[str, str]:
    """(the first read, the read made when the first is short) of a `facts.list` under
    the support test. The first tests the candidates of `WINDOW` pages. For a read
    `named` by a subject, an object, an entity or a relation the second tests every
    candidate and is exact; for a read of the whole namespace it tests `SCAN` pages,
    and a second read still short is a truncated answer."""

    def page(scan: int) -> str:
        return list_sql(where, having=having, sort_by=sort_by, supported=True, past=past, scan=scan)

    return page(WINDOW), page(0 if named else SCAN)


def _role_sql(passing: str = "") -> str:
    """A neighbour's `role`, aggregated over the `side` of each of its relations: that
    side, or `both` when they are on both sides of the entity. `passing` names a column
    that marks the relations to count; a neighbour with none of them has the role ''."""
    if passing:
        least, most = f"minIf(side, {passing})", f"maxIf(side, {passing})"
    else:
        least, most = "min(side)", "max(side)"
    return f"if({least} = {most}, {least}, 'both')"


def related_sql(*, supported: bool = False, past: bool = False) -> str:
    """The neighbours of the entity spelled `{ent:Array(String)}` over any relation,
    one row a neighbour, strongest first and equal sums in name order, at most
    `{lim:UInt32}`. `co_occur` is the sum over both sides of the entity's relations,
    summed before the cut. `role` is the neighbour's side: `object` where the entity
    is the subject, `subject` where it is the object, `both` for a neighbour on both
    sides. `supported`: over the relations a row stands behind only, tested before the
    sum, so a neighbour only a deleted row related is not returned.

    The halves name a relation's side `side` and its sum `weight`, so the output's
    `role` and `co_occur` name the aggregates alone and no column under them."""
    interval = interval_sql(past=past)
    if not supported:
        halves = f"""
            SELECT object AS neighbor, 'object' AS side, sum(co_occur) AS weight
            FROM loom.entity_triples
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND subject IN {{ent:Array(String)}}
              AND {interval}
            GROUP BY object
            UNION ALL
            SELECT subject AS neighbor, 'subject' AS side, sum(co_occur) AS weight
            FROM loom.entity_triples
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND object IN {{ent:Array(String)}}
              AND {interval}
            GROUP BY subject"""
        reached = ""
    else:
        extra, names = _tested(past=past)
        followed = followed_sql(past=past, fact=RELATIONS)
        # One row a relation the entity is an end of; `weight` is not `co_occur`, which
        # would resolve to the aggregate inside its own sum.
        reached = support_sql(
            f"""
        SELECT subject, relation, object, sum(co_occur) AS weight{extra}
        FROM loom.entity_triples
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND (subject IN {{ent:Array(String)}} OR object IN {{ent:Array(String)}})
          AND {interval}
        GROUP BY subject, relation, object""",
            [*_TRIPLE, "weight", *names],
            fact=RELATIONS,
            past=past,
        )
        halves = f"""
            SELECT object AS neighbor, 'object' AS side, weight
            FROM reached
            WHERE subject IN {{ent:Array(String)}} AND {followed}
            UNION ALL
            SELECT subject AS neighbor, 'subject' AS side, weight
            FROM reached
            WHERE object IN {{ent:Array(String)}} AND {followed}"""
    return f"""{reached}
        SELECT neighbor, {_role_sql()} AS role, sum(weight) AS co_occur
        FROM ({halves}
        )
        WHERE neighbor NOT IN {{ent:Array(String)}}
        GROUP BY neighbor
        ORDER BY co_occur DESC, neighbor
        LIMIT {{lim:UInt32}}
    """


def related_window_sql(*, past: bool = False) -> str:
    """`related_sql` under the support test, over the relations the read can keep. The
    neighbours are ranked by the summed `co_occur` of every relation in the interval,
    both sides of the entity together, and only the relations of the first
    `lim * WINDOW` neighbours are tested, so the links and rows read do not grow with
    the entity's relations. A neighbour's `co_occur` and `role` are those of its
    relations that pass.

    A neighbour past the window has at most the sum it is ranked by. So a neighbour of
    the window keeps its place before all of them when every relation of it is
    supported, or when what is supported outweighs the first neighbour past the window
    (`bound`). The rows are `short` when neighbours lie past the window and fewer than
    `lim` of the window keep their place: one past it could then be among the first
    `lim`. A short read returns its first neighbour, supported or not, to carry the
    mark; with no relation that passes its `role` is ''."""
    ent = "{ent:Array(String)}"
    extra, names = _tested(past=past)
    window = f"{{lim:UInt32}} * {WINDOW}"
    ranked = ["neighbor", "total", "rn", "bound", "more"]
    columns = [*_TRIPLE, "weight", *names, "side", *ranked]
    reached = f"""
        SELECT {", ".join(columns)}
        FROM (
            SELECT *,
                   max(rn) OVER () > {window} AS more,
                   maxIf(total, rn = {window} + 1) OVER () AS bound
            FROM (
                SELECT *, dense_rank() OVER (ORDER BY total DESC, neighbor) AS rn
                FROM (
                    SELECT *, sum(weight) OVER (PARTITION BY neighbor) AS total
                    FROM (
                        SELECT subject, relation, object, sum(co_occur) AS weight{extra},
                               if(subject IN {ent}, object, subject) AS neighbor,
                               if(subject IN {ent}, 'object', 'subject') AS side
                        FROM loom.entity_triples
                        WHERE org = {{org:String}}
                          AND namespace = {{ns:String}}
                          AND (subject IN {ent} OR object IN {ent})
                          AND NOT (subject IN {ent} AND object IN {ent})
                          AND {interval_sql(past=past)}
                        GROUP BY subject, relation, object
                    )
                )
            )
        )
        WHERE rn <= {window}"""
    return f"""{support_sql(reached, columns, fact=RELATIONS, past=past)}
        SELECT neighbor, role, co_occur, short
        FROM (
            SELECT *,
                   countIf(held > 0 AND (co_occur > bound OR co_occur = total)) OVER ()
                       AS placed,
                   more AND placed < {{lim:UInt32}} AS short
            FROM (
                SELECT {", ".join(ranked)}, {_role_sql("ok")} AS role,
                       sumIf(weight, ok) AS co_occur, countIf(ok) AS held
                FROM (SELECT *, {followed_sql(past=past, fact=RELATIONS)} AS ok FROM reached)
                GROUP BY {", ".join(ranked)}
            )
        )
        WHERE held > 0 OR (short AND rn = 1)
        ORDER BY co_occur DESC, neighbor
        LIMIT {{lim:UInt32}}
    """


def related_statements(*, past: bool) -> tuple[str, str]:
    """(the first read, the read made when the first is short) of a `facts.related`
    under the support test, each one row a neighbour: the first tests the relations of
    the strongest `WINDOW` pages of neighbours, the second every relation of the
    entity, and is exact."""
    return related_window_sql(past=past), related_sql(supported=True, past=past)


# The keys that name each of the page's relations (`loom.entity_triple_memories`), at
# most `SOURCE_KEYS` a relation: the sources of a relation no row link is read for. Read
# with FINAL: without it the read's bytes fall but its wall time rises and the keys
# served at the cap change from call to call.
KEY_SOURCES_SQL = f"""
        SELECT subject, relation, object,
               groupArray({SOURCE_KEYS})(memory_key) AS source_keys
        FROM loom.entity_triple_memories FINAL
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND subject IN {{subjects:Array(String)}}
          AND relation IN {{relations:Array(String)}}
          AND object IN {{objects:Array(String)}}
        GROUP BY subject, relation, object
        """

# The statuses of the rows under each source key, a deleted row as `deleted`.
SOURCE_STATUSES_SQL = """
        SELECT memory_key,
               groupUniqArray(if(tombstoned_at IS NOT NULL, 'deleted', status)) AS statuses
        FROM loom.memory_embeddings FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND memory_key IN {keys:Array(String)}
        GROUP BY memory_key
        """
