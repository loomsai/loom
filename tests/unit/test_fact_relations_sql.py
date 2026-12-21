"""The text of the support test `facts.list`, `facts.related` and a labeled walk apply
to the relations they read (`server.memory.store.graph_support` with `RELATIONS`), now
and at a past time, and where each statement places it."""

from __future__ import annotations

import re

import pytest

from server.memory.domain.temporal_sql import GRAPH_HOLDER_SQL
from server.memory.store.fact_graph import _traverse_hop_sql
from server.memory.store.fact_relations import (
    SCAN,
    interval_sql,
    list_sql,
    list_statements,
    related_sql,
    related_statements,
    related_window_sql,
)
from server.memory.store.graph_support import (
    NOT_WITHDRAWN_SQL,
    PAIRS,
    RELATIONS,
    WALKED_RELATIONS,
    WINDOW,
    followed_sql,
    support_sql,
)

SCOPE = "org = {org:String} AND namespace = {ns:String}"
KEY = "agent, user_id, session_id, memory_key"
TRIPLE = "subject, relation, object"
HELD = f"({TRIPLE}) IN (SELECT {TRIPLE} FROM backed WHERE held)"
WHERE = ["org = {org:String}", "namespace = {ns:String}", interval_sql(past=False)]


def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


def _list(**kw: object) -> str:
    return _flat(list_sql(WHERE, having="", sort_by="co_occur", **kw))


def _hop(**kw: object) -> str:
    interval = interval_sql(past=bool(kw.get("past")))
    return _flat(
        _traverse_hop_sql(
            typed=True, relation_predicate="", validity_predicate=f"AND {interval}", **kw
        )
    )


def _supported_reads() -> dict[str, str]:
    """Every statement that serves relations under the support test, now and past."""
    return {
        "list": _list(supported=True),
        "list past": _list(supported=True, past=True),
        "list windowed": _list(supported=True, scan=WINDOW),
        "list windowed past": _list(supported=True, past=True, scan=SCAN),
        "related": _flat(related_sql(supported=True)),
        "related past": _flat(related_sql(supported=True, past=True)),
        "related windowed": _flat(related_window_sql()),
        "related windowed past": _flat(related_window_sql(past=True)),
        "hop": _hop(supported=True),
        "hop past": _hop(supported=True, past=True),
        "hop windowed": _hop(supported=True, windowed=True),
        "hop windowed past": _hop(supported=True, windowed=True, past=True, rank_by="cosine"),
    }


@pytest.mark.parametrize("read", sorted(_supported_reads()))
def test_the_links_and_their_rows_are_each_read_once(read: str) -> None:
    # Fails when a relation read tests support by the pair links, reads the links or
    # the rows again for a second test, or reads the stored versions when no `as_of`
    # was sent: only a past-time read asks which versions were redacted.
    sql = _supported_reads()[read]
    past = "past" in read
    assert sql.count("FROM loom.entity_triple_rows") == 1
    assert "loom.entity_edge_rows" not in sql and "loom.entity_triple_memories" not in sql
    assert sql.count("FROM loom.memory FINAL") == 1
    assert sql.count("FROM loom.memory_versions") == int(past)
    names = ("reached", "links", "backed", *(("redacted",) if past else ()))
    for name in names:
        assert sql.count(f") AS {name}_rows,") == 1
        assert sql.count(f"arrayJoin({name}_rows)") == 1
    assert ("redacted_rows" in sql) == past


def test_the_links_are_those_of_the_relations_the_read_reached() -> None:
    # Fails when the links are keyed by anything but the reached relations in the
    # order the links store them (the read would leave the `by_fact` projection), when
    # a read is not scoped to the namespace, or when a link at no value counts.
    sql = _flat(support_sql(f"SELECT {TRIPLE} FROM t", TRIPLE.split(", "), fact=RELATIONS))
    assert (
        f"SELECT {TRIPLE}, {KEY}, memory_id, content_sha256"
        f" FROM loom.entity_triple_rows WHERE {SCOPE}"
        f" AND ({TRIPLE}) IN (SELECT {TRIPLE} FROM reached)"
        " AND content_sha256 != '' ) ) AS links_rows,"
    ) in sql
    assert "FINAL" not in sql.split("AS links_rows,")[0]  # FINAL reads no projection


def test_a_relation_is_held_by_a_row_that_is_not_high() -> None:
    # Fails when a relation is held to the test of a pair, which a `high` row passes
    # for the entities its writer declared, or when a `high` row counts as one that
    # stated the relation at a past time.
    sql = _flat(support_sql(f"SELECT {TRIPLE} FROM t", TRIPLE.split(", "), fact=RELATIONS))
    assert GRAPH_HOLDER_SQL.endswith("AND sensitivity != 'high'")
    assert f"({GRAPH_HOLDER_SQL}) AS holds FROM loom.memory FINAL" in sql
    assert (
        f" WHERE {NOT_WITHDRAWN_SQL} AND sensitivity != 'high' ) AS h USING ({KEY}, memory_id)"
        f" GROUP BY {TRIPLE}"
    ) in sql
    assert RELATIONS.stating != PAIRS.stating == NOT_WITHDRAWN_SQL
    # The keys of the rows behind each relation: the holders now, every stating row.
    # Each list is cut after its sort, so the ten kept are the same at every read.
    holds = "h.holds AND h.content_sha256 = l.content_sha256"
    held = f"arraySlice(arraySort(groupUniqArrayIf(l.memory_key, {holds})), 1, 10) AS held_keys"
    assert held in sql
    assert "arraySlice(arraySort(groupUniqArray(l.memory_key)), 1, 10) AS stated_keys" in sql
    assert "groupUniqArray(10)" not in sql and "groupUniqArrayIf(10)" not in sql


def test_a_past_time_read_counts_no_link_of_a_redacted_version() -> None:
    # Fails when a past-time read serves a relation on the link of a version whose
    # text was redacted, reads the versions of rows no link names, or leaves the
    # redaction out of the test of pairs unchanged.
    sql = _flat(
        support_sql(f"SELECT {TRIPLE} FROM t", TRIPLE.split(", "), fact=RELATIONS, past=True)
    )
    link = f"{KEY}, memory_id, content_sha256"
    assert (
        f"SELECT DISTINCT {link} FROM loom.memory_versions WHERE {SCOPE}"
        f" AND ({KEY}) IN ( SELECT {KEY} FROM links) AND redacted_at IS NOT NULL"
    ) in sql
    of_link = ", ".join(f"l.{column}" for column in link.split(", "))
    assert (
        f") AS h USING ({KEY}, memory_id) WHERE ({of_link}) NOT IN ("
        f" SELECT {link} FROM redacted) GROUP BY {TRIPLE}"
    ) in sql
    pairs = _flat(support_sql("SELECT src, dst FROM t", ["src", "dst"], past=True))
    assert "memory_versions" not in pairs and "redacted" not in pairs


def test_a_relation_stored_only_as_facet_edges_passes_without_a_row() -> None:
    # Fails when a facet relation, which no row is linked to, is held to a row, or
    # when a relation a row stated passes on the facet mark of another.
    assert _flat(followed_sql(past=False, fact=RELATIONS)) == f"(facet_only OR {HELD})"
    assert _flat(followed_sql(past=True, fact=RELATIONS)) == _flat(
        f"""(facet_only OR (
            (open_rows > 0 AND {HELD})
            OR (ended_rows > 0 AND ({TRIPLE}) IN (SELECT {TRIPLE} FROM backed))))"""
    )
    related = (related_sql(supported=True), related_window_sql())
    for sql in (_list(supported=True), *map(_flat, related)):
        assert "countIf(provenance != 'facet') = 0 AS facet_only" in sql
    assert "provenance != 'facet' AS stated" in _hop(supported=True)
    assert "countIf(stated) = 0 AS facet_only" in _hop(supported=True)


def test_a_labeled_hop_names_each_relation_as_it_is_stored() -> None:
    # Fails when a hop reached from a relation's object tests the relation the other
    # way round, or trims to the top-K before the test.
    walked = "if(direction = 'out', src, dst), relation, if(direction = 'out', dst, src)"
    assert ", ".join(WALKED_RELATIONS.reached) == walked
    hop = _hop(supported=True)
    assert f"AND ({TRIPLE}) IN (SELECT {walked} FROM reached)" in hop
    test = f"(facet_only OR ({walked}) IN (SELECT {TRIPLE} FROM backed WHERE held))"
    assert hop.index(f"WHERE {test}") < hop.index("LIMIT {top_k_per_hop:UInt32} BY src")
    assert hop.count("FROM loom.entity_triples") == 2  # the two halves, once
    windowed = _hop(supported=True, windowed=True)
    assert f"FROM (SELECT *, {test} AS ok FROM reached)" in windowed
    plain = _hop()
    assert "entity_triple_rows" not in plain and "facet_only" not in plain


def test_a_list_tests_its_relations_before_it_ranks_them() -> None:
    # Fails when the page is cut before the support test (a page whose strongest
    # relations lost their rows would come back short), or when the sources of a
    # relation are not the keys of the rows behind it.
    for past, keys in ((False, "held_keys"), (True, "stated_keys")):
        sql = _list(supported=True, past=past)
        test = _flat(followed_sql(past=past, fact=RELATIONS))
        order = "co_occur DESC, last_seen DESC, subject, relation, object"
        assert f"SELECT * FROM reached WHERE {test} ORDER BY {order} LIMIT {{lim:UInt32}}" in sql
        assert f"b.{keys} AS source_keys" in sql
        assert sql.count("LIMIT") == 1 and " rn" not in sql and "short" not in sql
    plain = _list()
    assert "entity_triple_rows" not in plain and "reached" not in plain
    assert plain.endswith("ORDER BY co_occur DESC, last_seen DESC LIMIT {lim:UInt32}")


def test_a_windowed_list_tests_a_run_of_candidates_and_says_when_it_is_short() -> None:
    # Fails when a windowed list tests candidates outside its run, calls a page short
    # by the rows it keeps and not by the supported relations of the run, or returns
    # no row to carry the mark when none of the run is supported.
    assert (WINDOW, SCAN) == (4, 50)
    for scan in (WINDOW, SCAN):
        sql = _list(supported=True, scan=scan)
        run = f"{{lim:UInt32}} * {scan}"
        order = "co_occur DESC, last_seen DESC, subject, relation, object"
        reached = sql.split(") AS reached_rows,", 1)[0]
        assert f"row_number() OVER (ORDER BY {order}) AS rn" in reached
        assert f"count() OVER () > {run} AS more" in reached
        assert f"ORDER BY {order} LIMIT {run} + 1 ) ) WHERE rn <= {run}" in reached
        assert "countIf(ok) OVER () AS held_rows, more AND held_rows < {lim:UInt32} AS short" in sql
        assert "WHERE ok OR (short AND rn = 1) ORDER BY rn LIMIT {lim:UInt32}" in sql


def test_a_named_list_falls_back_to_the_exact_read_and_an_unnamed_one_to_its_budget() -> None:
    # Fails when a list filtered by a name answers a cut-off page, or a list of the
    # whole namespace falls back to a read that tests every relation of the namespace.
    page = {"having": "", "sort_by": "recency", "past": False}
    first, exact = list_statements(WHERE, **page, named=True)
    again, budget = list_statements(WHERE, **page, named=False)
    assert first == again and f"{{lim:UInt32}} * {WINDOW}" in first
    assert " rn" not in _flat(exact) and "short" not in exact
    assert f"{{lim:UInt32}} * {SCAN}" in budget and "short" in budget
    assert "last_seen DESC, co_occur DESC, subject, relation, object" in _flat(exact)


def test_a_relations_interval_is_half_open() -> None:
    # Fails when a relation whose end is the read's second is served as current.
    assert interval_sql(past=False) == "(valid_to IS NULL OR valid_to > now())"
    assert interval_sql(past=True) == (
        "(valid_from IS NULL OR valid_from <= {as_of:DateTime}) "
        "AND (valid_to IS NULL OR valid_to > {as_of:DateTime})"
    )
    related = (related_sql(), related_sql(supported=True), related_window_sql())
    for sql in (*related, _list(), _list(supported=True)):
        assert ">= now()" not in sql and "valid_to > now()" in sql


# A neighbour's `role` over the side of each of its relations, and over those that pass.
ROLE = "if(min(side) = max(side), min(side), 'both') AS role"
ROLE_OF_PASSING = "if(minIf(side, ok) = maxIf(side, ok), minIf(side, ok), 'both') AS role"
# One row a neighbour, both sides summed, cut after the sum; equal sums in name order.
NEIGHBOURS = "GROUP BY neighbor ORDER BY co_occur DESC, neighbor LIMIT {lim:UInt32}"


def test_the_neighbours_are_summed_over_supported_relations_only() -> None:
    # Fails when a neighbour is counted on a relation no row stands behind, or the
    # test is applied after the sum: a neighbour only a deleted row related would stay.
    # And when the rows are cut before a neighbour's two sides are summed, or the cut
    # of equal sums is not the same at every read.
    sql = _flat(related_sql(supported=True))
    test = _flat(followed_sql(past=False, fact=RELATIONS))
    assert sql.count("FROM loom.entity_triples") == 1
    assert "(subject IN {ent:Array(String)} OR object IN {ent:Array(String)})" in sql
    for side, end, other in (("object", "subject", "object"), ("subject", "object", "subject")):
        assert (
            f"SELECT {other} AS neighbor, '{side}' AS side, weight FROM reached"
            f" WHERE {end} IN {{ent:Array(String)}} AND {test}"
        ) in sql
    assert sql.index(f"AND {test}") < sql.index("GROUP BY neighbor")
    plain = _flat(related_sql())
    assert "entity_triple_rows" not in plain and plain.count("FROM loom.entity_triples") == 2
    for side, other in (("object", "object"), ("subject", "subject")):
        assert f"SELECT {other} AS neighbor, '{side}' AS side, sum(co_occur) AS weight" in plain
    for whole in (sql, plain):
        assert f"SELECT neighbor, {ROLE}, sum(weight) AS co_occur FROM (" in whole
        assert whole.endswith(f"WHERE neighbor NOT IN {{ent:Array(String)}} {NEIGHBOURS}")
        assert whole.count("LIMIT") == 1


def test_no_related_statement_ranks_a_neighbours_sides_apart() -> None:
    # Fails when a statement groups, partitions or orders by `role`: a neighbour on
    # both sides of the entity would be two rows, each ranked by one side's sum, and
    # the cut could fall between them.
    keys = r"(?:GROUP|PARTITION|ORDER) BY (\w+(?: DESC)?(?:, \w+(?: DESC)?)*)"
    for past in (False, True):
        whole = related_sql(supported=True, past=past)
        for sql in map(_flat, (related_sql(past=past), whole, related_window_sql(past=past))):
            assert sql.count(" AS role") == 1
            named = {key for clause in re.findall(keys, sql) for key in clause.split(", ")}
            assert "neighbor" in named and not named & {"role", "side"}, named


def test_a_windowed_related_tests_its_strongest_neighbours_and_says_when_it_is_short() -> None:
    # Fails when the first read of `facts.related` tests the relations of a neighbour
    # outside its window, ranks the window by anything but the sum of every relation
    # in the interval over both sides, calls itself an answer while a neighbour past
    # the window could outrank one it keeps, returns no row to carry the mark, or
    # gives a neighbour the side of a relation that did not pass.
    ent = "{ent:Array(String)}"
    for past in (False, True):
        first, whole = related_statements(past=past)
        assert whole == related_sql(supported=True, past=past) and "short" not in whole
        sql = _flat(first)
        test = _flat(followed_sql(past=past, fact=RELATIONS))
        run = f"{{lim:UInt32}} * {WINDOW}"
        reached = sql.split(") AS reached_rows,", 1)[0]
        assert reached.count("FROM loom.entity_triples") == 1
        assert f"if(subject IN {ent}, object, subject) AS neighbor" in reached
        assert f"AND NOT (subject IN {ent} AND object IN {ent})" in reached
        assert f"if(subject IN {ent}, 'object', 'subject') AS side" in reached
        assert "sum(weight) OVER (PARTITION BY neighbor) AS total" in reached
        assert "dense_rank() OVER (ORDER BY total DESC, neighbor) AS rn" in reached
        assert f"max(rn) OVER () > {run} AS more" in reached
        assert f"maxIf(total, rn = {run} + 1) OVER () AS bound" in reached
        assert reached.rstrip().endswith(f"WHERE rn <= {run} )")
        ranked = "neighbor, total, rn, bound, more"
        summed = "sumIf(weight, ok) AS co_occur, countIf(ok) AS held"
        assert (
            f"SELECT {ranked}, {ROLE_OF_PASSING}, {summed}"
            f" FROM (SELECT *, {test} AS ok FROM reached) GROUP BY {ranked} )"
        ) in sql
        assert (
            "countIf(held > 0 AND (co_occur > bound OR co_occur = total)) OVER () AS placed,"
            " more AND placed < {lim:UInt32} AS short"
        ) in sql
        assert sql.endswith(
            "WHERE held > 0 OR (short AND rn = 1)"
            " ORDER BY co_occur DESC, neighbor LIMIT {lim:UInt32}"
        )


PLAIN_LIMIT = "ORDER BY src, pair_co_occur DESC, dst LIMIT {top_k_per_hop:UInt32} BY src"
CLOSURE_LIMIT = "ORDER BY pair_co_occur DESC, src, dst LIMIT 1 BY dst LIMIT {cap:UInt32}"


@pytest.mark.parametrize("supported, past", [(False, False), (True, False), (True, True)])
def test_a_closure_hop_is_one_half_of_the_walk_and_lists_each_new_node_once(
    supported: bool, past: bool
) -> None:
    # Fails when a closure reads the other direction, keeps a per-parent top-K that cuts
    # the closure short, returns one node per relation or parent, or when its text
    # differs from the plain hop in anything but the half it reads and its limit.
    plain = _hop(supported=supported, past=past)
    out_half = re.search(r"FROM \( (SELECT subject AS src.*?) UNION ALL", plain)
    in_half = re.search(r"UNION ALL (SELECT object AS src.*?) \) GROUP BY", plain)
    assert out_half and in_half and plain.count(PLAIN_LIMIT) == 1
    expected = {
        "out": plain.replace(f" UNION ALL {in_half[1]}", ""),
        "in": plain.replace(f"{out_half[1]} UNION ALL ", ""),
    }
    for closure in ("out", "in"):
        sql = _hop(supported=supported, past=past, closure=closure)
        assert sql == expected[closure].replace(PLAIN_LIMIT, CLOSURE_LIMIT)
        assert "UNION ALL" not in sql and "top_k_per_hop" not in sql
        assert sql.endswith(CLOSURE_LIMIT)
    assert "subject IN {frontier:Array(String)}" in out_half[1]
    assert "object IN {frontier:Array(String)}" in in_half[1]


@pytest.mark.parametrize(
    "typed, rank_by, windowed",
    [(False, "co_occur", False), (True, "specificity", False), (True, "co_occur", True)],
)
def test_a_closure_hop_is_typed_ranked_by_co_occurrence_and_not_windowed(
    typed: bool, rank_by: str, windowed: bool
) -> None:
    with pytest.raises(ValueError, match="closure hop"):
        _traverse_hop_sql(
            typed=typed,
            relation_predicate="",
            validity_predicate="",
            rank_by=rank_by,
            supported=True,
            windowed=windowed,
            closure="out",
        )
