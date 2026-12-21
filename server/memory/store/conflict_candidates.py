"""The statements a conflict check reads its peer candidates with: the two-stage
nearest-vectors / rows-by-sort-key pair, and the pinned-rows statement a narrowed
writer adds, and any writer whose candidates ran out inside the reach."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core.vectors.index.classes import Method
from server.memory.domain import fact_scope, memory_stage

# The most peers a conflict check weighs per fact.
PEER_LIMIT = 10


def not_renamed_key(params: Mapping[str, Any], alias: str = "") -> str:
    """The clause that widens a peer statement's own-key exclusion to the key a move
    renames (`renamed_key` in `params`): the destination write stands for the row under
    that key, so that row is no more its peer than the one under its own key. '' for
    any other write."""
    if "renamed_key" not in params:
        return ""
    column = f"{alias}.memory_key" if alias else "memory_key"
    return f" AND {column} != {{renamed_key:String}}"


async def peer_candidates(
    ch: Any, params: Mapping[str, Any], in_scope: str, k: int, *, method: Method
) -> list[dict[str, Any]]:
    """At most `k` nearest private vectors of the write's namespace and read scope
    (`in_scope`), nearest first: agent, user_id, session_id, memory_key and dist, in one
    statement. `method` is the scope's serving vector method: `exact` reads full precision, and
    `codes_first` reads the codes first where they apply; `hnsw` and `ivf` read as
    `codes_first`."""
    sql = _peer_candidates_sql(k, in_scope, quantized=False if method == "exact" else None)
    rows: list[dict[str, Any]] = await ch.query_all(sql, params={**params, "k": k})
    return rows


def _peer_candidates_sql(limit: int, in_scope: str = "", *, quantized: bool | None = None) -> str:
    """Stage A: the namespace's nearest vectors, nothing else read; `in_scope`
    is the read-scope clause (`scope_and`), with a move's `not_renamed_key`. Only private
    vectors: a promoted copy's (`scope = 'shared'`) has no `loom.memory` row, so stage B
    never keeps it and it would only take a place. No type filter: the memory row's type
    is the one that counts, and stage B applies it.
    `quantized` False reads full precision whatever the deployment says; None reads the
    codes first where they apply (`vector_search_settings`)."""
    from server.core.vectors.search_settings import vector_search_settings

    return (
        """
        SELECT agent, user_id, session_id, memory_key,
               """
        + "cosineDistance(embedding, {emb:Array(Float32)})"
        + """ AS dist
        FROM loom.memory_embeddings FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND scope = 'private'
          AND memory_key != {self_key:String}
          AND tombstoned_at IS NULL
          AND embedding_dim = {dim:UInt16}
          AND embedding.size0 = {dim:UInt16}"""
        + in_scope
        + """
        ORDER BY dist ASC
        LIMIT {k:UInt32}
        """
        + vector_search_settings(limit=limit, quantized=quantized, table="loom.memory_embeddings")
    )


# Stage B: the candidates' rows, by sort key, with the row filters, whether each reads
# undecided (`memory_stage`): a decided write disputes no undecided peer, and the tags its
# scope key reads (`fact_scope.peers_for` keeps the write's own).
_PEER_ROWS_SQL = (
    """
        SELECT memory_id, memory_key, value, pinned,
               agent, user_id, session_id, run_id, valid_at,
               """
    + memory_stage.UNDECIDED_SQL
    + """ AS undecided,
               """
    + fact_scope.scope_tags_sql()
    + """ AS scope_tags
        FROM loom.memory FINAL
        PREWHERE org = {org:String}
          AND namespace = {ns:String}
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}
        WHERE memory_type = {mt:String}
          AND tombstoned_at IS NULL
          AND status IN ('active', 'conflicted')
        """
)


# The pinned peers anywhere in the namespace: a pinned row outside the writer's
# read scope still blocks a close write (pinned is a namespace-wide invariant). A pinned
# row is never undecided, so these rows carry no `undecided` column.
# The pinned rows' keys come from `loom.memory` first, so the memory row decides type
# and liveness (a vector row's own type is never read) and only those keys' vectors
# are read. Every pinned row is weighed by distance, not only the nearest few vectors.
# Only the write's scope key (`fact_scope.peer_sql`, bound by `peer_params`) takes one
# of the `PEER_LIMIT` places: a pinned rule never refuses an override it cannot change.
# `pinned_skip` prunes the granules that hold no pinned row under FINAL; the exact mode
# keeps every granule that holds a newer version of a kept row, so an unpinned head
# still hides its older pinned version.
_PINNED_ROW_FILTER = """m.org = {org:String}
          AND m.namespace = {ns:String}
          AND m.memory_type = {mt:String}
          AND m.memory_key != {self_key:String}
          AND m.pinned = 1
          AND m.tombstoned_at IS NULL
          AND m.status IN ('active', 'conflicted')
          AND """ + fact_scope.peer_sql("m.")


def pinned_peers_sql(row_clause: str = "") -> str:
    """The pinned peers within reach, nearest first; `row_clause` is appended to the
    memory row's filter (alias `m`): a move's `not_renamed_key`, and the read scope's
    `scope_and` when only the writer's own pinned rows are read."""
    row_filter = _PINNED_ROW_FILTER + row_clause
    return f"""
        SELECT
            m.memory_id, m.memory_key, m.value, m.pinned,
            m.agent, m.user_id, m.session_id, m.run_id, m.valid_at,
            {fact_scope.scope_tags_sql("m.")} AS scope_tags,
            e.dist AS dist
        FROM loom.memory m FINAL
        JOIN (
            SELECT agent, user_id, session_id, memory_key,
                   cosineDistance(embedding, {{emb:Array(Float32)}}) AS dist
            FROM loom.memory_embeddings FINAL
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND (agent, user_id, session_id, memory_key) IN (
                  SELECT m.agent, m.user_id, m.session_id, m.memory_key
                  FROM loom.memory m FINAL
                  WHERE {row_filter})
              AND tombstoned_at IS NULL
              AND embedding_dim = {{dim:UInt16}}
              AND length(embedding) = {{dim:UInt16}}
        ) e
          ON  e.agent = m.agent AND e.user_id = m.user_id
          AND e.session_id = m.session_id AND e.memory_key = m.memory_key
        WHERE {row_filter}
          AND e.dist <= {{max_dist:Float32}}
        ORDER BY dist ASC
        LIMIT {PEER_LIMIT}
        SETTINGS use_skip_indexes_if_final = 1, use_skip_indexes_if_final_exact_mode = 1
        """
