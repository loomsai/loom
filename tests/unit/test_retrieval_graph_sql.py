"""The statement builders of memory.search's graph expansion
(`server/memory/app/retrieval/graph.py`, `server/memory/store/graph_reads.py`): which
predicates every branch of a hop carries, and where the hop and the triple match place
the support test. The hop is proximity-only: no typed-triple branch. Pure string
checks."""

from __future__ import annotations

import re

from server.memory.app.retrieval import graph as g
from server.memory.store.graph_reads import (
    expansion_hop_sql,
    sharing_memories_sql,
    triple_match_sql,
)


def _norm(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


def test_edge_validity_always_drops_retired_edges() -> None:
    assert g._edge_validity(False, None) == " AND invalid_at IS NULL"
    assert g._edge_validity(True, "2026-01-01") == " AND invalid_at IS NULL"  # AS-OF: dated
    assert g._edge_validity(True, "  ") == (
        " AND invalid_at IS NULL AND (valid_to IS NULL OR valid_to >= now())"
    )
    assert g._edge_validity(True, None).endswith("valid_to >= now())")


def test_one_hop_reads_every_edge_source_in_both_directions() -> None:
    validity = g._edge_validity(True, None)
    sql = _norm(expansion_hop_sql(validity))
    assert sql.startswith("SELECT neighbor, sum(w) AS weight, argMax(seed, w) AS via_seed")
    assert sql.count("FROM loom.entity_edges") == 2
    assert sql.count("FROM loom.operator_edges FINAL") == 2
    assert "loom.entity_triples" not in sql
    # Every branch is tenant- and scope-bound.
    branches = sql.count("FROM loom.")
    assert sql.count("org = {org:String}") == branches
    assert sql.count("namespace IN {ns_scope:Array(String)}") == branches
    assert sql.count("co_occur >= {min_co:UInt32}") == 2
    assert sql.count("valid_to >= now()") == 2  # the two co-occurrence branches
    assert "GROUP BY neighbor" in sql


def test_one_hop_without_validity_carries_no_expiry() -> None:
    sql = _norm(expansion_hop_sql(""))
    assert "loom.entity_triples" not in sql
    assert "valid_to >= now()" not in sql


def test_a_supported_hop_tests_the_pairs_of_the_seeds_in_their_own_namespace() -> None:
    # Fails when the hop follows a pair no row of its namespace names, tests a pair of
    # a namespace the relink pass has not reached, tests after the rank, or asks a row
    # of an asserted link, which has none.
    sql = _norm(expansion_hop_sql(g._edge_validity(True, None), supported=True))
    assert sql.count("FROM loom.entity_edges") == 2 and sql.count("FROM loom.entity_edge_rows") == 1
    assert sql.count("FROM loom.operator_edges FINAL") == 2
    # The links and the rows are read in the tested namespaces, each fact with its own.
    assert sql.count("org = {org:String} AND namespace IN {tested:Array(String)}") == 2
    assert (
        "(namespace, entity_a, entity_b) IN"
        " (SELECT namespace, least(src, dst), greatest(src, dst) FROM reached)"
    ) in sql
    assert "USING (namespace, agent, user_id, session_id, memory_key, memory_id)" in sql
    followed = (
        "FROM reached WHERE namespace NOT IN {tested:Array(String)}"
        " OR (namespace, least(src, dst), greatest(src, dst)) IN"
        " (SELECT namespace, entity_a, entity_b FROM backed WHERE held) UNION ALL"
    )
    assert followed in sql
    assert sql.index(followed) < sql.index("ORDER BY weight DESC")
    assert "{ns:String}" not in sql


def test_a_dated_supported_hop_tests_a_pair_as_a_past_time_walk_does() -> None:
    # Fails when a hop at the query's date holds a pair with a recorded end to a row
    # that is live now.
    sql = _norm(expansion_hop_sql(g._edge_validity(True, "2026-01-01"), supported=True, past=True))
    assert "countIf(valid_to IS NULL) AS open_rows" in sql
    assert "(open_rows > 0 AND (namespace, least(src, dst), greatest(src, dst)) IN" in sql
    assert "OR (ended_rows > 0 AND (namespace, least(src, dst), greatest(src, dst)) IN" in sql


def test_a_supported_triple_match_returns_the_keys_of_the_rows_that_state_the_relation() -> None:
    # Fails when the match reads a relation's keys by name (`entity_triple_memories`
    # keeps the key of a deleted or revised row), or caps the keys below `max_keys`.
    filters = [["relation IN {rels0:Array(String)}", "subject = {sub0:String}"]]
    sql = _norm(triple_match_sql(filters, max_keys=50, supported=True))
    assert "loom.entity_triple_memories" not in sql
    assert sql.count("FROM loom.entity_triples") == 1 and sql.count("loom.entity_triple_rows") == 1
    assert "AND relation IN {rels0:Array(String)} AND subject = {sub0:String}" in sql
    assert "AND (valid_to IS NULL OR valid_to > now())" in sql
    holds = "h.holds AND h.content_sha256 = l.content_sha256"
    assert f"arraySlice(arraySort(groupUniqArrayIf(l.memory_key, {holds})), 1, 50)" in sql
    assert "SELECT arrayJoin(b.held_keys) AS memory_key" in sql
    assert sql.endswith("ORDER BY matches DESC, memory_key LIMIT 50")


def test_the_triple_match_before_the_sweep_is_one_line_with_no_comment() -> None:
    # Fails when a line comment reaches the one-line statement: it swallows the closing
    # parenthesis and the leg fails open.
    sql = triple_match_sql([["relation IN {rels0:Array(String)}"]], max_keys=50)
    assert "\n" not in sql and "--" not in sql
    assert "tm.relation IN {rels0:Array(String)} AND (t.valid_to IS NULL" in sql


def test_the_supported_sharing_read_tests_the_asked_memory_too() -> None:
    # Fails when the entities of the asked memory are read from its key links alone: a
    # memory revised away from an entity, or deleted, would still share it. Also fails
    # when the asked key is read from the cut list of a pair's keys, which a pair more
    # rows hold than the cut can leave it out of.
    sql = _norm(sharing_memories_sql(supported=True))
    reached = sql.split("AS reached_rows")[0]
    assert "memory_key != {k:String}" not in reached
    holds = "h.holds AND h.content_sha256 = l.content_sha256"
    assert f"max({holds} AND l.memory_key = {{k:String}}) AS held_own" in sql
    assert (
        "WHERE memory_key != {k:String}"
        " AND ent IN (SELECT arrayJoin([entity_a, entity_b]) FROM backed WHERE held_own)"
    ) in sql
    # The form before the sweep reads both sides by key name, as it did.
    before = _norm(sharing_memories_sql())
    assert "backed" not in before and "AND other.memory_key != {k:String} AND" in before


def test_the_supported_sharing_read_follows_no_hub_and_ranks_every_key() -> None:
    # Fails when the read reaches the pairs of an entity over the hub degree, which are
    # a large share of the namespace's; when a hub is shared through a pair of the
    # asked memory, or the other entity of that pair is not; or when the keys of a pair
    # are cut below what a pair that is reached can hold, so that the cut and not the
    # count ranks the memories.
    from server.memory.store.graph_reads import HUB_DEGREE

    sql = _norm(sharing_memories_sql(supported=True))
    followed = "(SELECT entity FROM ends WHERE NOT hub)"
    assert f"GROUP BY entity HAVING sum(degree) > {HUB_DEGREE}) AS hub" in sql
    reached = sql.split("AS ends_rows")[1].split("AS reached_rows")[0]
    assert f"AND entity_a IN {followed} UNION ALL" in reached
    assert f"SELECT entity_a, entity_b FROM own WHERE entity_b IN {followed}" in reached
    assert f"if(entity_a IN {followed}, entity_a, entity_b) AS ent FROM backed WHERE held )" in sql
    assert f", 1, {HUB_DEGREE}) AS held_keys" in sql
    # The links of the asked key are read by name once.
    assert sql.count("memory_key = {k:String}") == 2  # the read of `own` and `held_own`
