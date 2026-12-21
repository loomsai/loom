"""The statements the facts plane walks the triple graph with: one traversal
hop, the edge set a path search reads, one frontier of that search, and the hub degree
check."""

from __future__ import annotations

from typing import Literal

from server.memory.store.graph_support import (
    PAIRS,
    WALKED_RELATIONS,
    Fact,
    followed_sql,
    kept_sql,
    support_sql,
    window_sql,
)

# The strongest provenance tier among the rows behind one aggregated edge:
# extracted, then inferred (including an unset tier), then facet.
STRONGEST_PROVENANCE_SQL = (
    "argMin(provenance, multiIf(provenance = 'extracted', 0, provenance = 'facet', 2, 1))"
)
# The validity interval of one aggregated edge: the span of its observations' intervals. A
# bound one observation leaves open (NULL) is open for the edge, which `min` and `max`
# alone would not say: they skip NULL.
_VALIDITY_SQL = """,
               if(countIf(valid_from IS NULL) > 0, NULL, min(valid_from)) AS valid_from,
               if(countIf(valid_to IS NULL) > 0, NULL, max(valid_to)) AS valid_to"""

# One primary-key range over the SummingMergeTree the entity_degree MV feeds:
# the sum is the entity's total co-occurrence degree in the namespace (the
# same figure memory.search's expansion reads for `hub_skip_degree`). The
# aggregate alias is not the source column name (ILLEGAL_AGGREGATION). The
# rule is applied in Python, so one read serves both thresholds.
_HUB_DEGREE_SQL = """
    SELECT entity, sum(degree) AS d
    FROM loom.entity_degree
    WHERE org = {org:String}
      AND namespace = {ns:String}
      AND entity IN {ents:Array(String)}
    GROUP BY entity
"""


def _traverse_hop_sql(
    *,
    typed: bool,
    relation_predicate: str,
    validity_predicate: str,
    rank_by: str = "co_occur",
    supported: bool = False,
    past: bool = False,
    windowed: bool = False,
    closure: Literal["out", "in"] | None = None,
) -> str:
    """One hop of facts.traverse: the aggregated bidirectional edge set out
    of `frontier`, minus `visited`, top-K pairs per parent. The forward
    half is a primary-key range on (org, namespace, entity_a); the reverse
    half scans the namespace's edges once.

    `closure`, for a typed hop ranked by `co_occur` and not `windowed`: one half only,
    `out` (the frontier is the subject) or `in` (the frontier is the object), and no
    per-parent top-K. Each node not visited is returned once, through its strongest
    edge (`LIMIT 1 BY dst`), and at most `cap` of them, so the cap counts nodes, not
    rows: several relations or parents reaching one node take one place.

    `supported`: a pair, or with `typed` a relation, is kept only while a row stands
    behind it (`graph_support.followed_sql`; `past` for a walk with `as_of`), tested on
    the facts the hop reached and before the top-K, so a parent whose strongest facts
    lost their rows still yields its weaker supported ones. A relation stored only as
    facet edges has no row and is kept (`graph_support.RELATIONS`).

    `windowed`, with `supported`: the hop tests each parent's first candidates in rank
    order only and says in `short` when that may not be the answer above
    (`_windowed_hop_sql`).

    `rank_by` is what the per-parent top-K orders by:
    `co_occur` orders by the pair total alone; `specificity` and
    `cosine` join the namespace's `entity_degree` (one PK range, summed
    per entity) onto the pair's neighbour and order by
    `via_co_occur / degree` or `via_co_occur / sqrt(degree)`, co-mentions
    then name as the tie-break, and return the joined `degree` so the
    hub policy needs no second read. A neighbour the degree table does
    not know ranks as fully specific (degree taken as the pair itself)."""
    if closure is not None and (not typed or windowed or rank_by != "co_occur"):
        raise ValueError("a closure hop is typed, ranked by co_occur and not windowed")
    counts = _INTERVAL_COUNTS if supported and past else ""
    open_ended = _OPEN_ENDED if counts else ""
    fact = WALKED_RELATIONS if typed else PAIRS
    stated = _STATED if supported and typed else ""
    if stated:
        counts = _FACET_ONLY + counts
    if typed:
        out_half = f"""
                SELECT subject AS src, object AS dst, co_occur,
                       relation, 'out' AS direction, provenance,
                       valid_from, valid_to{stated}{open_ended}
                FROM loom.entity_triples
                WHERE org = {{org:String}}
                  AND namespace = {{ns:String}}
                  AND subject IN {{frontier:Array(String)}}
                  {relation_predicate}
                  {validity_predicate}"""
        in_half = f"""
                SELECT object AS src, subject AS dst, co_occur,
                       relation, 'in' AS direction, provenance,
                       valid_from, valid_to{stated}{open_ended}
                FROM loom.entity_triples
                WHERE org = {{org:String}}
                  AND namespace = {{ns:String}}
                  AND object IN {{frontier:Array(String)}}
                  {relation_predicate}
                  {validity_predicate}"""
        halves = {"out": out_half, "in": in_half}
        if closure is None:
            edge_union = f"""{out_half}
                UNION ALL{in_half}
        """
        else:
            edge_union = f"""{halves[closure]}
        """
    else:
        # A retired edge (invalid_at set) is not walked.
        edge_union = f"""
                SELECT entity_a AS src, entity_b AS dst, co_occur,
                       '' AS relation, '' AS direction, '' AS provenance,
                       valid_from, valid_to{open_ended}
                FROM loom.entity_edges
                WHERE org = {{org:String}}
                  AND namespace = {{ns:String}}
                  AND entity_a IN {{frontier:Array(String)}}
                  AND invalid_at IS NULL
                  {validity_predicate}
                UNION ALL
                SELECT entity_b AS src, entity_a AS dst, co_occur,
                       '' AS relation, '' AS direction, '' AS provenance,
                       valid_from, valid_to{open_ended}
                FROM loom.entity_edges
                WHERE org = {{org:String}}
                  AND namespace = {{ns:String}}
                  AND entity_b IN {{frontier:Array(String)}}
                  AND invalid_at IS NULL
                  {validity_predicate}
        """
    pairs = f"""
        -- The aggregate alias must NOT be `co_occur`: shadowing the source
        -- column makes ClickHouse resolve the HAVING reference into an
        -- aggregate-in-aggregate and reject the query with ILLEGAL_AGGREGATION.
        SELECT src, dst, relation, direction,
               toUInt32(sum(co_occur)) AS pair_co_occur,
               {STRONGEST_PROVENANCE_SQL} AS provenance{_VALIDITY_SQL}{counts}
        FROM (
{edge_union}
        )
        GROUP BY src, dst, relation, direction
        HAVING pair_co_occur >= {{min_co:UInt32}}
    """
    tested = [
        *_HOP_COLUMNS,
        *(("facet_only",) if stated else ()),
        *(_COUNT_COLUMNS if supported and past else ()),
    ]
    if supported and windowed:
        return _windowed_hop_sql(pairs, tested, rank_by=rank_by, past=past, fact=fact)
    returned = ", ".join(_HOP_COLUMNS)
    reached = ""
    if supported:
        # The facts the hop reached and may still visit: the support test keys the links
        # by them.
        reached = support_sql(
            f"""
        SELECT * FROM (
{pairs}
        )
        WHERE NOT has({{visited:Array(String)}}, dst)""",
            tested,
            fact=fact,
            past=past,
        )
        pairs = f"""
        SELECT {returned}
        FROM reached
        WHERE {followed_sql(past=past, fact=fact)}
    """
    if rank_by == "co_occur":
        # A closure keeps no per-parent top-K: each new node once, through its strongest
        # edge, so `cap` counts nodes.
        limit = (
            """ORDER BY src, pair_co_occur DESC, dst
    LIMIT {top_k_per_hop:UInt32} BY src"""
            if closure is None
            else """ORDER BY pair_co_occur DESC, src, dst
    LIMIT 1 BY dst
    LIMIT {cap:UInt32}"""
        )
        return f"""{reached}
    SELECT {returned}
    FROM (
{pairs}
    )
    WHERE NOT has({{visited:Array(String)}}, dst)
    {limit}
    """
    return f"""{reached}
    SELECT {returned}, degree
    FROM (
        SELECT {", ".join(f"p.{column} AS {column}" for column in _HOP_COLUMNS)},
               {_DEGREE_AND_SCORE[rank_by]} AS rank_score
        FROM (
{pairs}
        ) AS p{_DEGREE_JOIN}
    )
    WHERE NOT has({{visited:Array(String)}}, dst)
    ORDER BY src, rank_score DESC, pair_co_occur DESC, dst
    LIMIT {{top_k_per_hop:UInt32}} BY src
    """


# `degree` is the neighbour's total co-occurrence degree (entity_degree, summed per
# entity: one PK range over the namespace), joined onto the pairs `p`; an unknown
# neighbour scores as if its degree were the pair itself.
_DEGREE_JOIN = """
        LEFT JOIN (
            SELECT entity, toUInt32(sum(degree)) AS d
            FROM loom.entity_degree
            WHERE org = {org:String}
              AND namespace = {ns:String}
            GROUP BY entity
        ) AS deg ON deg.entity = p.dst"""
_DEGREE = """toUInt32(coalesce(deg.d, 0)) AS degree,
               toFloat64(p.pair_co_occur) / """
_DEGREE_AND_SCORE = {
    "specificity": _DEGREE + "greatest(degree, pair_co_occur)",
    "cosine": _DEGREE + "sqrt(greatest(degree, pair_co_occur))",
}


def _windowed_hop_sql(
    pairs: str, tested: list[str], *, rank_by: str, past: bool, fact: Fact
) -> str:
    """A hop under the support test that tests only the facts a parent can keep: of the
    aggregated `pairs` (their columns are `tested`) minus `visited`, each parent's first
    candidates in the hop's rank order (`graph_support.window_sql`), of which it keeps
    the first `top_k_per_hop` a row stands behind (`kept_sql`). The rows are those of
    the hop that tests every fact before the top-K unless one has `short` set: the walk
    then reads that hop."""
    columns = list(tested)
    returned = list(_HOP_COLUMNS)
    candidates = f"""
                SELECT * FROM (
{pairs}
                )
                WHERE NOT has({{visited:Array(String)}}, dst)"""
    rank = "pair_co_occur DESC, dst"
    if rank_by != "co_occur":
        # Ranked as the hop above ranks: the degrees are joined before the window.
        candidates = f"""
                SELECT {", ".join(f"p.{column} AS {column}" for column in columns)},
                       {_DEGREE_AND_SCORE[rank_by]} AS rank_score
                FROM ({candidates}
                ) AS p{_DEGREE_JOIN}"""
        rank = f"rank_score DESC, {rank}"
        columns.append("degree")
        returned.append("degree")
    return window_sql(candidates, columns, rank=rank, fact=fact, past=past) + kept_sql(
        returned, past=past, fact=fact
    )


def _edge_set_sql(
    *,
    typed: bool,
    relation_predicate: str,
    validity_predicate: str,
    open_ended: bool = False,
) -> str:
    """The bidirectional, validity-filtered edge union facts.traverse and
    facts.path share: one row per raw observation, aggregated per (src, dst)
    by the caller. Co-occurrence edges carry no relation; typed edges carry
    the label and the direction relative to `src`. `open_ended`, for co-occurrence
    edges: each observation also says whether it has no recorded end, which the
    support test of a past-time path asks (`_path_frontier_sql`)."""
    ended = _OPEN_ENDED if open_ended else ""
    if typed:
        return f"""
                SELECT subject AS src, object AS dst, co_occur,
                       relation, 'out' AS direction, valid_from, valid_to
                FROM loom.entity_triples
                WHERE org = {{org:String}}
                  AND namespace = {{ns:String}}
                  {relation_predicate}
                  {validity_predicate}
                UNION ALL
                SELECT object AS src, subject AS dst, co_occur,
                       relation, 'in' AS direction, valid_from, valid_to
                FROM loom.entity_triples
                WHERE org = {{org:String}}
                  AND namespace = {{ns:String}}
                  {relation_predicate}
                  {validity_predicate}
        """
    # A retired edge (invalid_at set) is not walked.
    return f"""
                SELECT entity_a AS src, entity_b AS dst, co_occur,
                       '' AS relation, '' AS direction, valid_from, valid_to{ended}
                FROM loom.entity_edges
                WHERE org = {{org:String}}
                  AND namespace = {{ns:String}}
                  AND invalid_at IS NULL
                  {validity_predicate}
                UNION ALL
                SELECT entity_b AS src, entity_a AS dst, co_occur,
                       '' AS relation, '' AS direction, valid_from, valid_to{ended}
                FROM loom.entity_edges
                WHERE org = {{org:String}}
                  AND namespace = {{ns:String}}
                  AND invalid_at IS NULL
                  {validity_predicate}
        """


# What a hop returns of each pair, and a path frontier, before the rank.
_HOP_COLUMNS = (
    "src",
    "dst",
    "relation",
    "direction",
    "pair_co_occur",
    "provenance",
    "valid_from",
    "valid_to",
)
_PATH_COLUMNS = ("src", "dst", "relation", "direction", "pair_co_occur", "valid_from", "valid_to")
_COUNT_COLUMNS = ("open_rows", "ended_rows")
# Whether an observation has no recorded end, read beside the columns of an edge.
_OPEN_ENDED = """,
                       valid_to IS NULL AS open_ended"""
# What the support test of a past-time read asks of each pair: how many of its
# observations have no recorded end, and how many have one.
_INTERVAL_COUNTS = """,
               countIf(open_ended) AS open_rows,
               countIf(NOT open_ended) AS ended_rows"""
# Whether an observation of a relation is a row's statement and no facet edge, read
# beside the columns of an edge, and whether a relation is stored only as facet edges.
_STATED = """,
                       provenance != 'facet' AS stated"""
_FACET_ONLY = """,
               countIf(stated) = 0 AS facet_only"""


def _path_frontier_sql(
    edge_union: str, *, supported: bool = False, past: bool = False, windowed: bool = False
) -> str:
    """One frontier of facts.path: the neighbours of every entity in `frontier`, one row
    per (src, dst[, relation, direction]) pair with the pair's observation total and its
    validity envelope, trimmed to the top-K per src by that total. `degree` is the
    untrimmed count, so the caller can tell that a trim happened.

    `supported`, for a path over co-occurrence pairs (`edge_union` is then
    `_edge_set_sql(typed=False, ...)`, with `open_ended` for a `past` path): a pair is
    crossed only while a row stands behind it, as a walk follows it
    (`graph_support.followed_sql`), tested before the trim.

    `windowed`, with `supported`: the frontier tests each src's first pairs by that
    total only (`graph_support.window_sql`) and keeps the first top-K a row stands
    behind. `degree` is then the supported pairs inside the window, which is above the
    top-K exactly when the untrimmed count is: a src with candidates past its window
    and no supported pair beyond the top-K inside it is `short`, and the path reads
    the frontier that tests every pair."""
    counts = _INTERVAL_COUNTS if supported and past else ""
    pairs = f"""
            SELECT src, dst, relation, direction,
                   toUInt32(sum(co_occur)) AS pair_co_occur{_VALIDITY_SQL}{counts}
            FROM (
{edge_union}
            )
            WHERE src IN {{frontier:Array(String)}}
            GROUP BY src, dst, relation, direction
            HAVING pair_co_occur >= {{min_co:UInt32}}"""
    if supported and windowed:
        tested = window_sql(
            pairs,
            [*_PATH_COLUMNS, *(_COUNT_COLUMNS if counts else ())],
            rank="pair_co_occur DESC, dst",
        )
        return tested + kept_sql([*_PATH_COLUMNS, "held_pairs AS degree"], past=past, spare=1)
    reached = ""
    if supported:
        reached = support_sql(pairs, [*_PATH_COLUMNS, *(_COUNT_COLUMNS if counts else ())])
        pairs = f"""
            SELECT {", ".join(_PATH_COLUMNS)} FROM reached
            WHERE {followed_sql(past=past)}"""
    return f"""{reached}
    SELECT src, dst, relation, direction, pair_co_occur, valid_from, valid_to, degree
    FROM (
        SELECT src, dst, relation, direction, pair_co_occur, valid_from, valid_to,
               row_number() OVER (PARTITION BY src ORDER BY pair_co_occur DESC, dst) AS rn,
               count() OVER (PARTITION BY src) AS degree
        FROM ({pairs}
        )
    )
    WHERE rn <= {{top_k_per_hop:UInt32}}
    ORDER BY src, rn
    """
