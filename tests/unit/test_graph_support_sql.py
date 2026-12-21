"""The text of the support test a walk and a path apply to the co-occurrence pairs they
read (`server.memory.store.graph_support`), now and at a past time, and where the hop
and the path frontier place it."""

from __future__ import annotations

import re

import pytest

from server.memory.domain.temporal_sql import EDGE_HOLDER_SQL
from server.memory.store.fact_graph import _edge_set_sql, _path_frontier_sql, _traverse_hop_sql
from server.memory.store.graph_support import (
    NOT_WITHDRAWN_SQL,
    WINDOW,
    followed_sql,
    kept_sql,
    read_once_sql,
    support_sql,
)

NOW = "AND (valid_to IS NULL OR valid_to >= now())"
SCOPE = "org = {org:String} AND namespace = {ns:String}"
KEY = "agent, user_id, session_id, memory_key"
PAIR = "(least(src, dst), greatest(src, dst))"
HELD = f"{PAIR} IN (SELECT entity_a, entity_b FROM backed WHERE held)"


def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


def _hop(**kw: object) -> str:
    return _flat(
        _traverse_hop_sql(typed=False, relation_predicate="", validity_predicate=NOW, **kw)
    )


def _frontier(*, supported: bool = False, past: bool = False, windowed: bool = False) -> str:
    edges = _edge_set_sql(
        typed=False,
        relation_predicate="",
        validity_predicate=NOW,
        open_ended=supported and past,
    )
    return _flat(_path_frontier_sql(edges, supported=supported, past=past, windowed=windowed))


def _supported_reads() -> dict[str, str]:
    """The hop and the path frontier under the support test, now and at a past time."""
    return {
        "hop now": _hop(supported=True),
        "hop ranked": _hop(supported=True, rank_by="specificity"),
        "hop past": _hop(supported=True, past=True),
        "frontier now": _frontier(supported=True),
        "frontier past": _frontier(supported=True, past=True),
        "windowed hop now": _hop(supported=True, windowed=True),
        "windowed hop ranked": _hop(supported=True, windowed=True, rank_by="cosine"),
        "windowed hop past": _hop(supported=True, windowed=True, past=True),
        "windowed frontier now": _frontier(supported=True, windowed=True),
        "windowed frontier past": _frontier(supported=True, windowed=True, past=True),
    }


@pytest.mark.parametrize("read", sorted(_supported_reads()))
def test_the_links_and_their_rows_are_each_read_once(read: str) -> None:
    # Fails when the test reads the links or the rows again for a second test (a
    # past-time read asks `backed` twice), or finds a row through its stored versions
    # or its key's links: a live row with no stored version, or whose key link an
    # erasure removed, would support nothing.
    sql = _supported_reads()[read]
    assert sql.count("FROM loom.entity_edge_rows") == 1
    assert sql.count("FROM loom.memory FINAL") == 1
    assert sql.count("loom.memory") == 1  # no read of the versions, and no second read
    assert "loom.memory_versions" not in sql and "loom.entity_edge_memories" not in sql
    # Each relation is gathered by a scalar subquery, which a statement evaluates once.
    for name in ("reached", "links", "backed"):
        assert sql.count(f") AS {name}_rows,") == 1
        assert sql.count(f"arrayJoin({name}_rows)") == 1
    assert "{days:UInt32}" not in sql and "{now_s:UInt32}" not in sql


def test_the_links_are_those_of_the_pairs_the_read_reached() -> None:
    # Fails when the links are keyed by anything but the reached pairs in the order the
    # links store them (the read would leave the `by_fact` projection), when a read is
    # not scoped to the namespace, or when a link at no value, which the relink pass
    # writes for a pair its row does not hold, counts as a value of the row.
    sql = _flat(support_sql("SELECT src, dst FROM t", ["src", "dst"]))
    assert (
        f"SELECT entity_a, entity_b, {KEY}, memory_id, content_sha256"
        f" FROM loom.entity_edge_rows WHERE {SCOPE}"
        " AND (entity_a, entity_b) IN (SELECT least(src, dst), greatest(src, dst) FROM reached)"
        " AND content_sha256 != '' ) ) AS links_rows,"
    ) in sql
    assert "FINAL" not in sql.split("AS links_rows,")[0]  # FINAL reads no projection


def test_the_rows_are_read_by_their_whole_sort_key() -> None:
    # Fails when the rows are found by `memory_id`, which is no key of `loom.memory`
    # (the read then goes through a skip index and reads the namespace), when the key
    # is tested after the merge, or when the id, the hash or the row's state is tested
    # before it: a part's older version of a row would then pass for its head.
    sql = _flat(support_sql("SELECT src, dst FROM t", ["src", "dst"]))
    rows = sql.split("FROM loom.memory FINAL", 1)[1]
    assert rows.startswith(
        f" PREWHERE {SCOPE} AND ({KEY}) IN ( SELECT {KEY} FROM links)"
        f" WHERE {NOT_WITHDRAWN_SQL} ) AS h USING ({KEY}, memory_id)"
    )
    prewhere = rows.split(" WHERE ", 1)[0]
    for column in ("memory_id", "content_sha256", "tombstoned_at", "status"):
        assert column not in prewhere
    assert "memory_id IN" not in sql
    # A link is kept only at the head's hash, and only where the head is a holder.
    assert (
        "SELECT l.entity_a AS entity_a, l.entity_b AS entity_b,"
        " max(h.holds AND h.content_sha256 = l.content_sha256) AS held FROM links AS l INNER JOIN"
        f" ( SELECT {KEY}, memory_id, content_sha256, ({EDGE_HOLDER_SQL}) AS holds"
    ) in sql
    assert sql.split("AS h USING")[1].startswith(f" ({KEY}, memory_id) GROUP BY entity_a, entity_b")
    assert NOT_WITHDRAWN_SQL == ("tombstoned_at IS NULL AND status NOT IN ('rejected', 'proposed')")


def test_a_read_now_keeps_a_pair_only_while_a_holder_names_it() -> None:
    # Fails when the present test is keyed by anything but the pairs the read reached,
    # in the order the links store them, or follows a pair a withdrawn or revised row
    # alone names.
    assert _flat(followed_sql(past=False)) == HELD


def test_a_past_time_read_holds_each_kind_of_observation_to_its_own_test() -> None:
    # Fails when a pair with a recorded end is held to a live row, or one with no
    # recorded end is served on a row that is no longer live.
    assert _flat(followed_sql(past=True)) == _flat(
        f"""(
        (open_rows > 0 AND {HELD})
        OR (ended_rows > 0 AND {PAIR} IN (SELECT entity_a, entity_b FROM backed)))"""
    )


def test_several_names_share_one_with_and_each_is_read_once() -> None:
    # Fails when a relation is named by a plain common table expression, which the
    # statement reads again at each place that names it.
    assert _flat(
        read_once_sql(
            ("reached", "SELECT a, b FROM t", ["a", "b"]),
            ("links", "SELECT c FROM reached", ["c"]),
        )
    ) == _flat(
        """
        WITH (
            SELECT groupArray((a, b)) FROM (SELECT a, b FROM t
            )
        ) AS reached_rows,
        reached AS (
            SELECT r.1 AS a, r.2 AS b FROM (SELECT arrayJoin(reached_rows) AS r)
        ),
        (
            SELECT groupArray((c)) FROM (SELECT c FROM reached
            )
        ) AS links_rows,
        links AS (
            SELECT r.1 AS c FROM (SELECT arrayJoin(links_rows) AS r)
        )"""
    )


HOP_COLUMNS = "src, dst, relation, direction, pair_co_occur, provenance, valid_from, valid_to"


def test_a_hop_tests_the_pairs_it_reached_before_it_ranks_them() -> None:
    # Fails when the hop trims to the top-K before the support test (a parent whose
    # strongest pairs lost their rows would then yield nothing), tests pairs that end at
    # an entity the walk already visited, or reads the edges more than once.
    for rank_by in ("co_occur", "specificity", "cosine"):
        hop = _hop(rank_by=rank_by, supported=True)
        assert hop.startswith(f"WITH ( SELECT groupArray(({HOP_COLUMNS})) FROM ( SELECT * FROM (")
        reached, rest = hop.split(
            ") WHERE NOT has({visited:Array(String)}, dst) ) ) AS reached_rows,", 1
        )
        assert reached.count("FROM loom.entity_edges") == 2  # the two halves, once
        assert "loom.entity_edges" not in rest and "entity_edge_rows" not in reached
        assert f"SELECT {HOP_COLUMNS} FROM reached WHERE {HELD}" in rest
        assert rest.index(f"WHERE {HELD}") < rest.index("LIMIT {top_k_per_hop:UInt32} BY src")
        assert "open_rows" not in hop and "open_ended" not in hop


def test_a_past_time_hop_counts_the_observations_with_and_without_a_recorded_end() -> None:
    # Fails when a past-time hop cannot tell an observation with a recorded end from one
    # without, which the two tests of `followed_sql` are held apart by.
    hop = _hop(supported=True, past=True)
    assert hop.count("valid_to IS NULL AS open_ended") == 2
    assert "countIf(open_ended) AS open_rows, countIf(NOT open_ended) AS ended_rows" in hop
    assert f"groupArray(({HOP_COLUMNS}, open_rows, ended_rows))" in hop
    assert _flat(followed_sql(past=True)) in hop


def test_a_hop_with_no_support_test_reads_no_link_and_no_row() -> None:
    # Fails when a walk of a namespace the relink pass has not gone past joins the rows:
    # it reads the graph tables alone.
    for hop in (_hop(), _hop(past=True), _hop(rank_by="specificity")):
        assert "entity_edge_rows" not in hop and "loom.memory" not in hop
        assert "reached" not in hop and "open_ended" not in hop


PATH_COLUMNS = "src, dst, relation, direction, pair_co_occur, valid_from, valid_to"


def test_a_path_frontier_tests_its_pairs_before_it_trims_them() -> None:
    # Fails when a path counts or ranks a pair no row stands behind: `degree`, which
    # tells the caller a trim happened, and the top-K are taken after the test.
    for past in (False, True):
        frontier = _frontier(supported=True, past=past)
        test = _flat(followed_sql(past=past))
        counts = ", open_rows, ended_rows" if past else ""
        assert frontier.startswith(f"WITH ( SELECT groupArray(({PATH_COLUMNS}{counts})) FROM (")
        assert f"FROM ( SELECT {PATH_COLUMNS} FROM reached WHERE {test} )" in frontier
        assert frontier.count("FROM loom.entity_edges") == 2  # the two halves, once
        assert ("open_ended" in frontier) == past
    plain = _frontier()
    assert "entity_edge_rows" not in plain and "reached" not in plain
    assert "open_ended" not in plain


# The first candidates of each parent a windowed read tests, and the pairs it keeps.
TESTED = f"{{top_k_per_hop:UInt32}} * {WINDOW}"
KEEPS = "{top_k_per_hop:UInt32}"
VISITED = "WHERE NOT has({visited:Array(String)}, dst)"


def _window(rank: str) -> str:
    """The cut a windowed read makes of its candidates, per parent in the order `rank`."""
    return (
        f"FROM ( SELECT *, row_number() OVER (PARTITION BY src ORDER BY {rank}) AS rn,"
        f" count() OVER (PARTITION BY src) > {TESTED} AS more FROM ("
    )


def _kept(columns: str, test: str, needs: str = KEEPS) -> str:
    """What a windowed read keeps of the pairs it tested, and when a parent is short."""
    return (
        f"SELECT {columns}, short FROM ( SELECT *,"
        " countIf(ok) OVER (PARTITION BY src) AS held_pairs,"
        f" more AND held_pairs < {needs} AS short"
        f" FROM (SELECT *, {test} AS ok FROM reached) )"
        f" WHERE ok OR (short AND rn = 1) ORDER BY src, rn LIMIT {KEEPS} BY src"
    )


def test_a_windowed_hop_tests_only_the_first_candidates_of_each_parent() -> None:
    # Fails when the window is cut over the whole hop and not per parent (a busy parent
    # would take the window of the others), when it is cut in another order than the
    # hop ranks in or before the visited entities are dropped (the first supported
    # pairs in rank order would not be the hop's), or when the test reads the links of
    # pairs outside the windows.
    assert WINDOW == 4
    ranks = {
        "co_occur": "pair_co_occur DESC, dst",
        "specificity": "rank_score DESC, pair_co_occur DESC, dst",
        "cosine": "rank_score DESC, pair_co_occur DESC, dst",
    }
    for rank_by, rank in ranks.items():
        degree = "" if rank_by == "co_occur" else ", degree"
        hop = _hop(rank_by=rank_by, supported=True, windowed=True)
        reached, rest = hop.split(") AS reached_rows,", 1)
        assert reached.startswith(
            f"WITH ( SELECT groupArray(({HOP_COLUMNS}{degree}, rn, more)) FROM ("
            f" SELECT {HOP_COLUMNS}{degree}, rn, more {_window(rank)}"
        )
        assert reached.endswith(f") ) WHERE rn <= {TESTED} ) ")
        # The candidates are the hop's pairs minus the visited, ranked before the cut.
        assert reached.index(VISITED) < reached.index(f"WHERE rn <= {TESTED}")
        assert reached.count("FROM loom.entity_edges") == 2  # the two halves, once
        assert ("FROM loom.entity_degree" in reached) == bool(degree)
        # The test names the windowed pairs alone: the links are those of `reached`.
        assert "loom.entity_edges" not in rest and "loom.entity_degree" not in rest
        assert "IN (SELECT least(src, dst), greatest(src, dst) FROM reached)" in rest
        assert rest.endswith(_kept(f"{HOP_COLUMNS}{degree}", HELD))
        assert hop.count("LIMIT") == 1  # the top-K of each parent, after the test


def test_a_windowed_read_is_short_by_the_pairs_of_its_window_not_by_the_rows_it_keeps() -> None:
    # Fails when a parent is called short by the rows the read keeps (at most the top-K,
    # so no parent with candidates past its window would ever be whole), when a parent
    # with no candidate past its window is called short, or when a short parent with no
    # supported pair returns no row: the caller would take a cut answer for the whole.
    for past in (False, True):
        kept = _flat(kept_sql(["src", "dst"], past=past))
        test = _flat(followed_sql(past=past))
        assert kept == _kept("src, dst", test)
        inner, outer = kept.split(f" FROM (SELECT *, {test} AS ok FROM reached) ) ")
        # Counted over every pair of the window, before the rows are cut to the top-K.
        assert "countIf(ok) OVER (PARTITION BY src) AS held_pairs" in inner
        assert f"more AND held_pairs < {KEEPS} AS short" in inner
        # A short parent's first candidate sorts first, so the top-K keeps it.
        assert outer == f"WHERE ok OR (short AND rn = 1) ORDER BY src, rn LIMIT {KEEPS} BY src"


def test_a_windowed_past_time_hop_carries_the_counts_its_test_asks() -> None:
    # Fails when the window drops the counts of observations with and without a
    # recorded end, which the two tests of a past-time read are held apart by.
    hop = _hop(supported=True, past=True, windowed=True)
    counted = f"{HOP_COLUMNS}, open_rows, ended_rows, rn, more"
    assert hop.startswith(f"WITH ( SELECT groupArray(({counted})) FROM ( SELECT {counted} FROM (")
    assert hop.endswith(_kept(HOP_COLUMNS, _flat(followed_sql(past=True))))


def test_a_windowed_path_frontier_knows_whether_a_trim_happened() -> None:
    # Fails when a windowed frontier cannot tell the path that a src has more supported
    # pairs than it keeps: `degree` counts the supported pairs of the window, and a src
    # with candidates past its window and no supported pair beyond the top-K inside it
    # is short, so `degree` is above the top-K exactly when the untrimmed count is.
    for past in (False, True):
        frontier = _frontier(supported=True, past=past, windowed=True)
        counts = ", open_rows, ended_rows" if past else ""
        columns = f"{PATH_COLUMNS}{counts}, rn, more"
        assert frontier.startswith(
            f"WITH ( SELECT groupArray(({columns})) FROM ( SELECT {columns}"
            f" {_window('pair_co_occur DESC, dst')}"
        )
        reached, rest = frontier.split(") AS reached_rows,", 1)
        assert reached.endswith(f") ) WHERE rn <= {TESTED} ) ")
        assert reached.count("FROM loom.entity_edges") == 2 and "loom.entity_edges" not in rest
        assert rest.endswith(
            _kept(
                f"{PATH_COLUMNS}, held_pairs AS degree",
                _flat(followed_sql(past=past)),
                needs=f"{KEEPS} + 1",
            )
        )


def test_a_read_that_is_not_windowed_is_the_statement_that_tests_every_pair() -> None:
    # Fails when the statement a short read falls back to is itself cut to a window.
    for sql in (_hop(supported=True), _frontier(supported=True)):
        assert " rn, more" not in sql and "short" not in sql and "held_pairs" not in sql
    assert _hop(windowed=True) == _hop()  # no window without the test
    assert _frontier(windowed=True) == _frontier()
