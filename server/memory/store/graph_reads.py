"""The statements the readers of the entity graph other than the `facts` operations
send: the expansion hop and the triple match of graph-mode search, the entities a
namespace summary and an outline rank, the pairs the communities pass partitions, the
graph export, and the memories that share a memory's entities.

Each statement has two forms. The first is how a namespace is read until the relink
pass has gone past it. The second (`supported`) is the read under the support test
(`store.graph_support`): a pair or a relation is read only while a live row's current
value names it, tested before the read ranks or cuts. A reader places the test and
never restates it."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from server.memory.store.fact_graph import _traverse_hop_sql
from server.memory.store.fact_relations import _INTERVAL_COUNTS, interval_sql
from server.memory.store.graph_support import (
    RELATIONS,
    SCOPED_PAIRS,
    STORED_PAIRS,
    followed_sql,
    support_sql,
)


def _dated(not_expired: str) -> str:
    """The predicates of a pair's observation in an expansion hop after its weight: the
    interval at the query's date (`{qd:String}`, '' for none; a NULL bound is always
    valid) and `not_expired`."""
    return f"""(
            {{qd:String}} = '' OR (
              (valid_from IS NULL OR valid_from <= parseDateTimeBestEffortOrNull({{qd:String}}))
              AND (valid_to IS NULL OR valid_to >= parseDateTimeBestEffortOrNull({{qd:String}}))
            )
          ){not_expired}"""


# The links between memories an agent or a person asserted, out of and into the seeds,
# each once with its heaviest author row's weight.
_ASSERTED_LINKS = """
        SELECT to_key AS neighbor,
               max(toUInt32(greatest(weight, 1.0))) AS w,
               from_key AS seed
        FROM loom.operator_edges FINAL
        WHERE org = {org:String}
          AND namespace IN {ns_scope:Array(String)}
          AND from_key IN {seeds:Array(String)}
          AND tombstoned_at IS NULL
        GROUP BY namespace, from_key, to_key, relation
        UNION ALL
        SELECT from_key AS neighbor,
               max(toUInt32(greatest(weight, 1.0))) AS w,
               to_key AS seed
        FROM loom.operator_edges FINAL
        WHERE org = {org:String}
          AND namespace IN {ns_scope:Array(String)}
          AND to_key IN {seeds:Array(String)}
          AND tombstoned_at IS NULL
        GROUP BY namespace, from_key, to_key, relation"""


def expansion_hop_sql(not_expired: str, *, supported: bool = False, past: bool = False) -> str:
    """One expansion hop of graph-mode search: the neighbours of `{seeds}` over the
    co-occurrence pairs of the namespaces `{ns_scope}` and over the asserted links,
    both directions, strongest first, at most `{lim}`, each with the seed that carried
    its heaviest vote.

    `supported`: a pair of a namespace in `{tested:Array(String)}` is followed only
    while a live row of that namespace names both ends in its current value
    (`graph_support.SCOPED_PAIRS`), tested on the pairs of the seeds before the rank;
    `past`, for a hop at the query's date, tests it as a walk with `as_of` does. A pair
    of another namespace of the scope is followed on its interval, and an asserted link
    is its writer's, with no row behind it. A seed is no hub (the caller drops those),
    so the pairs tested do not grow with the namespace."""
    dated = _dated(not_expired)
    if not supported:
        return f"""
    SELECT neighbor, sum(w) AS weight,
           argMax(seed, w) AS via_seed
    FROM (
        SELECT entity_b AS neighbor, co_occur AS w,
               entity_a AS seed
        FROM loom.entity_edges
        WHERE org = {{org:String}}
          AND namespace IN {{ns_scope:Array(String)}}
          AND entity_a IN {{seeds:Array(String)}}
          AND co_occur >= {{min_co:UInt32}}
          -- NULL bounds = always valid; query_date set = AS-OF.
          AND {dated}
        UNION ALL
        SELECT entity_a AS neighbor, co_occur AS w,
               entity_b AS seed
        FROM loom.entity_edges
        WHERE org = {{org:String}}
          AND namespace IN {{ns_scope:Array(String)}}
          AND entity_b IN {{seeds:Array(String)}}
          AND co_occur >= {{min_co:UInt32}}
          AND {dated}
        UNION ALL{_ASSERTED_LINKS}
    )
    WHERE neighbor NOT IN {{exclude:Array(String)}}
    GROUP BY neighbor
    ORDER BY weight DESC
    LIMIT {{lim:UInt32}}
    """
    counts = _INTERVAL_COUNTS if past else ""
    # One row a pair of a seed in a namespace; `pair_w` is not `w`, which would resolve
    # to the aggregate inside its own sum.
    pairs = f"""
        SELECT namespace, src, dst, sum(w) AS pair_w{counts}
        FROM (
            SELECT namespace, entity_a AS src, entity_b AS dst, co_occur AS w, valid_to
            FROM loom.entity_edges
            WHERE org = {{org:String}}
              AND namespace IN {{ns_scope:Array(String)}}
              AND entity_a IN {{seeds:Array(String)}}
              AND co_occur >= {{min_co:UInt32}}
              AND {dated}
            UNION ALL
            SELECT namespace, entity_b AS src, entity_a AS dst, co_occur AS w, valid_to
            FROM loom.entity_edges
            WHERE org = {{org:String}}
              AND namespace IN {{ns_scope:Array(String)}}
              AND entity_b IN {{seeds:Array(String)}}
              AND co_occur >= {{min_co:UInt32}}
              AND {dated}
        )
        WHERE dst NOT IN {{exclude:Array(String)}}
        GROUP BY namespace, src, dst"""
    columns = ["namespace", "src", "dst", "pair_w", *(("open_rows", "ended_rows") if past else ())]
    return f"""{support_sql(pairs, columns, fact=SCOPED_PAIRS)}
    SELECT neighbor, sum(w) AS weight,
           argMax(seed, w) AS via_seed
    FROM (
        SELECT dst AS neighbor, pair_w AS w, src AS seed
        FROM reached
        WHERE namespace NOT IN {{tested:Array(String)}}
           OR {followed_sql(past=past, fact=SCOPED_PAIRS)}
        UNION ALL{_ASSERTED_LINKS}
    )
    WHERE neighbor NOT IN {{exclude:Array(String)}}
    GROUP BY neighbor
    ORDER BY weight DESC
    LIMIT {{lim:UInt32}}
    """


def triple_match_sql(
    filters: Sequence[Sequence[str]], *, max_keys: int, supported: bool = False
) -> str:
    """The memory keys whose relations match a query triple, by how many observations
    of a matched relation they are linked to, at most `max_keys`. `filters` holds, for
    each query triple, the predicates over a relation's `subject`, `relation` and
    `object`.

    The first form reads the keys a matched relation is linked to by name. `supported`:
    a key is returned only for a relation a live row under that key states in its
    current value (the `held_keys` of `graph_support`'s `backed`, at most `max_keys` a
    relation), so a row is not boosted for a relation its value no longer states, and a
    relation stored only as facet edges, which no row states, boosts none.

    No line comment may be placed in the first form: it is sent as one line, where a
    `-- ...` swallows the closing parenthesis."""
    if not supported:
        selects = [
            "SELECT tm.memory_key "
            "FROM loom.entity_triple_memories AS tm "
            "INNER JOIN loom.entity_triples AS t "
            "ON t.org = tm.org "
            "AND t.namespace = tm.namespace "
            "AND t.subject = tm.subject "
            "AND t.relation = tm.relation "
            "AND t.object = tm.object "
            "WHERE "
            + " AND ".join(
                ["tm.org = {org:String}", "tm.namespace = {ns:String}"]
                + [f"tm.{predicate}" for predicate in where]
            )
            + " AND (t.valid_to IS NULL OR t.valid_to >= now())"
            for where in filters
        ]
        return (
            "SELECT memory_key, count() AS matches FROM ("
            + " UNION ALL ".join(selects)
            + ") GROUP BY memory_key ORDER BY matches DESC, memory_key "
            + f"LIMIT {int(max_keys)}"
        )
    matched = "\n            UNION ALL".join(
        f"""
            SELECT subject, relation, object
            FROM loom.entity_triples
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND {" AND ".join(where)}
              AND {interval_sql(past=False)}"""
        for where in filters
    )
    # One row a matched relation, with its observations over every query triple.
    relations = f"""
        SELECT subject, relation, object, count() AS observed
        FROM ({matched}
        )
        GROUP BY subject, relation, object"""
    stated = replace(RELATIONS, source_keys=int(max_keys))
    return f"""{support_sql(relations, ["subject", "relation", "object", "observed"], fact=stated)}
    SELECT memory_key, sum(observed) AS matches
    FROM (
        SELECT arrayJoin(b.held_keys) AS memory_key, t.observed AS observed
        FROM reached AS t
        INNER JOIN backed AS b
            ON b.subject = t.subject AND b.relation = t.relation AND b.object = t.object
    )
    GROUP BY memory_key
    ORDER BY matches DESC, memory_key
    LIMIT {int(max_keys)}
    """


# The namespace's entities by the summed `co_occur` of their pairs that were not
# retired, strongest first. Read from the pairs and not from `loom.entity_degree`, which
# sums every pair ever inserted and never forgets one whose `invalid_at` was stamped or
# that its TTL dropped. It ranks: a name is listed from it only after `named_statements`
# found a pair a live row names for it.
TOP_ENTITIES_SQL = """
            SELECT node AS entity, sum(co_occur) AS degree
            FROM loom.entity_edges
            ARRAY JOIN [entity_a, entity_b] AS node
            WHERE org = {org:String}
              AND namespace = {ns:String}
              AND invalid_at IS NULL
            GROUP BY node
            ORDER BY degree DESC
            LIMIT {lim:UInt32}
            """

# The namespace's entities by their degree in `loom.entity_degree`, which ranks and
# names no fact: an outline lists a hub from it only after `named_statements` found a
# pair a live row names for it.
HUBS_SQL = (
    "SELECT entity, max(degree) AS degree FROM loom.entity_degree "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "GROUP BY entity ORDER BY degree DESC, entity LIMIT {lim:UInt32}"
)


def named_statements() -> tuple[str, str]:
    """(the first read, the read made when the first is short) of the entities of
    `{frontier:Array(String)}` that a pair a live row names holds: one row an entity,
    its strongest such pair, as one hop of a walk that keeps one pair a parent
    (`{top_k_per_hop:UInt32}` 1, `{min_co:UInt32}` 1, `{visited:Array(String)}` empty).
    The first tests each entity's strongest pairs only and marks an entity `short` when
    it has more; the second tests every pair of the entities and is exact."""

    def hop(*, windowed: bool) -> str:
        return _traverse_hop_sql(
            typed=False,
            relation_predicate="",
            validity_predicate="AND (valid_to IS NULL OR valid_to >= now())",
            supported=True,
            windowed=windowed,
        )

    return hop(windowed=True), hop(windowed=False)


def community_pairs_sql(*, supported: bool = False, counted: bool = False) -> str:
    """The namespace's strongest current pairs for the communities pass: at most
    `{lim:UInt32}`, by the summed `co_occur` (at least `{min_co:UInt32}`), then by name,
    so the cut inside a weight band is the same every pass.

    `supported`: of those pairs, the ones a live row names in its current value; each
    row also has `candidates`, how many pairs were tested, so the pass can tell that
    the namespace holds more than it read. The pairs tested are bounded by `lim`, as
    the pairs read are.

    `counted`: one row, `pairs`, how many pairs the read holds before any test. A
    tested read that returns no row carries no `candidates`: this says whether it held
    every pair of the namespace or was cut at `lim`."""
    strongest = """
        SELECT entity_a, entity_b, sum(co_occur) AS w
        FROM loom.entity_edges
        WHERE org = {org:String} AND namespace = {ns:String}
          AND (valid_to IS NULL OR valid_to >= now())
          AND invalid_at IS NULL
        GROUP BY entity_a, entity_b
        HAVING w >= {min_co:UInt32}
        ORDER BY w DESC, entity_a, entity_b
        LIMIT {lim:UInt32}
        """
    if counted:
        return f"SELECT count() AS pairs FROM ({strongest})"
    if not supported:
        return strongest
    return f"""{support_sql(strongest, ["entity_a", "entity_b", "w"], fact=STORED_PAIRS)}
        SELECT entity_a, entity_b, w, (SELECT count() FROM reached) AS candidates
        FROM reached
        WHERE {followed_sql(past=False, fact=STORED_PAIRS)}
        ORDER BY w DESC, entity_a, entity_b
        """


def export_pairs_sql(*, live_only: bool, supported: bool = False) -> str:
    """Every co-occurrence pair of a namespace that was not retired, with its summed
    `co_occur` and its interval, strongest first. `live_only` keeps the pairs whose
    interval has not ended; `supported`, with it, only those a live row names in its
    current value.

    Each aggregate is aliased under its column's name, and a bare name beside it reads
    the alias: a column read is named by its table."""
    live = " AND (entity_edges.valid_to IS NULL OR entity_edges.valid_to > now())"
    pairs = f"""
        SELECT entity_a, entity_b, sum(co_occur) AS co_occur, max(last_seen) AS last_seen,
               min(valid_from) AS valid_from, max(valid_to) AS valid_to
        FROM loom.entity_edges
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND invalid_at IS NULL{live if live_only else ""}
        GROUP BY entity_a, entity_b"""
    order = """
        ORDER BY co_occur DESC, entity_a, entity_b
        """
    if not (supported and live_only):
        return pairs + order
    columns = ["entity_a", "entity_b", "co_occur", "last_seen", "valid_from", "valid_to"]
    return f"""{support_sql(pairs, columns, fact=STORED_PAIRS)}
        SELECT {", ".join(columns)}
        FROM reached
        WHERE {followed_sql(past=False, fact=STORED_PAIRS)}{order}"""


def export_relations_sql(*, live_only: bool, supported: bool = False) -> str:
    """Every relation of a namespace that was not retired, with its summed `co_occur`,
    strongest first, as `export_pairs_sql` reads the pairs. A relation stored only as
    facet edges has no row and is kept under `supported` (`graph_support.RELATIONS`)."""
    live = " AND (entity_triples.valid_to IS NULL OR entity_triples.valid_to > now())"
    tested = supported and live_only
    facet_only = """,
               countIf(entity_triples.provenance != 'facet') = 0 AS facet_only"""
    relations = f"""
        SELECT subject, relation, object, sum(co_occur) AS co_occur,
               max(confidence) AS confidence,
               argMax(provenance, entity_triples.last_seen) AS provenance,
               max(last_seen) AS last_seen{facet_only if tested else ""}
        FROM loom.entity_triples
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND invalid_at IS NULL{live if live_only else ""}
        GROUP BY subject, relation, object"""
    order = """
        ORDER BY co_occur DESC, subject, relation, object
        """
    if not tested:
        return relations + order
    columns = ["subject", "relation", "object", "co_occur", "confidence", "provenance", "last_seen"]
    return f"""{support_sql(relations, [*columns, "facet_only"], fact=RELATIONS)}
        SELECT {", ".join(columns)}
        FROM reached
        WHERE {followed_sql(past=False, fact=RELATIONS)}{order}"""


# The total degree past which an entity is a hub to a read that follows an entity's
# pairs to what else names it: an entity that common does not say which memories belong
# together, and its pairs can be a large share of the namespace's. The expansion of a
# search drops a seed past it, and `sharing_memories_sql` an entity.
HUB_DEGREE = 500

# The most keys of the rows behind one pair `sharing_memories_sql` reads. It cuts none:
# each pair that read reaches has an end that is no hub, a key holds a pair by an
# observation of it, and an entity's degree counts every observation of its pairs.
_HELD_PAIRS = replace(STORED_PAIRS, sources=True, source_keys=HUB_DEGREE, own="{k:String}")

# The pairs the key name of the memory `{k}` is linked to.
_OWN_PAIRS = """
        SELECT DISTINCT entity_a, entity_b
        FROM loom.entity_edge_memories
        WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {k:String}"""

# The entities of those pairs, each with whether it is a hub, from `loom.entity_degree`
# by its sort key.
_OWN_ENTITIES = f"""
        SELECT entity, entity IN (
            SELECT entity
            FROM loom.entity_degree
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND entity IN (SELECT arrayJoin([entity_a, entity_b]) FROM own)
            GROUP BY entity
            HAVING sum(degree) > {HUB_DEGREE}) AS hub
        FROM (SELECT DISTINCT arrayJoin([entity_a, entity_b]) AS entity FROM own)"""

# The entities of `{k}` whose pairs the read follows.
_FOLLOWED = "SELECT entity FROM ends WHERE NOT hub"


def sharing_memories_sql(*, supported: bool = False) -> str:
    """The memories that share an entity with the memory `{k:String}`: one row a memory
    key with up to four of the shared entities, the keys sharing most first, at most
    `{lim:UInt32}`. An entity is shared with a memory that names it first in a pair.
    Under the test it is also shared with one that holds a pair of `{k}` that names it
    second, where the first entity of that pair is a hub.

    The first form reads both sides by the pairs a key name is linked to. `supported`:
    an entity is shared only while a live row under `{k}` names it in a pair of its
    current value (`held_own` of `graph_support`'s `backed`), and a key is counted only
    for a pair a live row under it names so (`held_keys`). Every such key is ranked
    before the cut to `lim`. A memory that was deleted, or revised away from the entity,
    is not listed and lists none.

    The tested form follows no pair of a hub (`HUB_DEGREE`), so it tests the pairs of
    the other entities of `{k}` and the pairs of `{k}` itself that hold one of them,
    and no more as the namespace grows: a memory that shares only a hub is not listed.
    It reads the links of `{k}` by key name once (`own`), which scans the namespace's
    links by name as the first form does."""
    if not supported:
        return """
        SELECT memory_key, groupUniqArray(4)(ent) AS shared FROM (
        SELECT other.memory_key AS memory_key, other.entity_a AS ent
        FROM loom.entity_edge_memories AS other
        WHERE other.org = {org:String} AND other.namespace = {ns:String}
          AND other.memory_key != {k:String}
          AND other.entity_a IN (
            SELECT entity_a FROM loom.entity_edge_memories
            WHERE org = {org:String} AND namespace = {ns:String}
              AND memory_key = {k:String}
            UNION ALL
            SELECT entity_b FROM loom.entity_edge_memories
            WHERE org = {org:String} AND namespace = {ns:String}
              AND memory_key = {k:String})
        ) GROUP BY memory_key ORDER BY length(shared) DESC, memory_key LIMIT {lim:UInt32}
        """
    # The pairs a followed entity is first in, and the pairs of `{k}` one is second in:
    # the test of `{k}` reads those, and each has an end that is no hub.
    pairs = f"""
        SELECT DISTINCT entity_a, entity_b
        FROM (
            SELECT entity_a, entity_b
            FROM loom.entity_edge_memories
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND entity_a IN ({_FOLLOWED})
            UNION ALL
            SELECT entity_a, entity_b FROM own
            WHERE entity_b IN ({_FOLLOWED})
        )"""
    read_first = [
        ("own", _OWN_PAIRS, ["entity_a", "entity_b"]),
        ("ends", _OWN_ENTITIES, ["entity", "hub"]),
    ]
    tested = support_sql(pairs, ["entity_a", "entity_b"], fact=_HELD_PAIRS, first=read_first)
    # A pair is reached through its first entity, or as a pair of `{k}` through its
    # second: the entity it shares is the one it was reached through.
    return f"""{tested}
        SELECT memory_key, groupUniqArray(4)(ent) AS shared FROM (
            SELECT arrayJoin(held_keys) AS memory_key,
                   if(entity_a IN ({_FOLLOWED}), entity_a, entity_b) AS ent
            FROM backed
            WHERE held
        )
        WHERE memory_key != {{k:String}}
          AND ent IN (SELECT arrayJoin([entity_a, entity_b]) FROM backed WHERE held_own)
        GROUP BY memory_key ORDER BY length(shared) DESC, memory_key LIMIT {{lim:UInt32}}
        """
