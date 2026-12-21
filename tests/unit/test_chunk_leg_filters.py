"""A chunk hit obeys the read's filters.

The canonical memory parent supplies the served-status and time gate. Hard
tags additionally require a matching `memory_embeddings` parent, and excluded
tags a parent key no row of which carries one. Both stages and neighbour
windows share the predicates; session-only chunks remain eligible.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.test_memory_search_service import StubCH, _q

_PARENT_IN = "c.parent_memory_key IN (SELECT memory_key FROM loom.memory_embeddings FINAL"
_PARENT_NOT_IN = (
    "(c.agent, if(c.user_id = '', '-', c.user_id), "
    "if(c.session_id = '', '-', c.session_id), c.parent_memory_key) NOT IN "
    "(SELECT agent, if(user_id = '', '-', user_id), "
    "if(session_id = '', '-', session_id), memory_key FROM loom.memory FINAL"
)

# The parents of the chunks a statement names, in both anonymous spellings.
_KEYED = (
    "(agent, user_id, session_id, memory_key) IN (SELECT agent, "
    "arrayJoin(if(user_id IN ('', '-'), ['', '-'], [user_id])), "
    "arrayJoin(if(session_id IN ('', '-'), ['', '-'], [session_id])), "
    "parent_memory_key FROM loom.memory_chunks WHERE org = {org:String} "
    "AND namespace = {ns:String} AND "
)


def _cands(*pairs: tuple[str, int]) -> list[dict[str, Any]]:
    return [
        {"session_id": s, "chunk_index": i, "distance": 0.1 * (k + 1), "parent_memory_key": "p"}
        for k, (s, i) in enumerate(pairs)
    ]


async def _both_stages(q) -> tuple[tuple[str, dict], tuple[str, dict]]:
    from server.memory.app.retrieval.chunks import _search_memory_chunks

    ch = StubCH()
    ch.query_all_returns.append(_cands(("s1", 0), ("s2", 1)))
    ch.query_all_returns.append([])
    await _search_memory_chunks(ch, q, {"q": q.query_vec})
    assert len(ch.query_all_calls) == 2
    return ch.query_all_calls[0], ch.query_all_calls[1]


def test_default_read_excludes_nonserved_known_parents_without_dropping_orphans() -> None:
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(), params)
    assert _PARENT_NOT_IN in pred
    assert "NOT (tombstoned_at IS NULL AND status IN ('active', 'conflicted'))" in pred
    assert "WHERE org = {org:String} AND namespace = {ns:String}" in pred
    assert _PARENT_IN not in pred  # A session without a memory parent is still evidence.


def test_soft_tags_are_a_boost_not_a_gate() -> None:
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(tags=["workflow:w"], tags_soft=True), params)
    assert _PARENT_NOT_IN in pred
    assert "hasAny(tags" not in pred


@pytest.mark.asyncio
async def test_hard_tags_gate_both_stages_through_the_parent() -> None:
    (sql1, p1), (sql2, p2) = await _both_stages(_q(tags=["workflow:w"], agent="bot"))
    for sql, params in ((sql1, p1), (sql2, p2)):
        assert _PARENT_IN in sql
        assert "hasAny(tags, {tags:Array(String)})" in sql  # the fact leg's tag clause
        assert "status IN (" in sql and "tombstoned_at IS NULL" in sql
        assert "agent = {agent:String}" in sql  # a private read stays per-agent
        assert params["tags"] == ["workflow:w"] and params["agent"] == "bot"
    # stage 1 stays the shape the codes-first read serves: the predicate is a
    # WHERE term, not a JOIN, and there is no FINAL on the chunk table itself
    assert "FROM loom.memory_chunks AS c\n" in sql1 and "JOIN" not in sql1


def test_every_tag_and_excluded_tags_gate_through_the_parent() -> None:
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(tags=["a", "b"], tags_every=True, exclude_tags=["wip"]), params)
    assert _PARENT_NOT_IN in pred
    assert _PARENT_IN in pred and "hasAll(tags, {tags:Array(String)})" in pred
    # the required tags' subquery holds no exclusion; the exclusion is its own NOT IN
    assert "NOT hasAny" not in pred
    assert "c.parent_memory_key NOT IN (SELECT memory_key FROM loom.memory_embeddings FINAL" in pred
    assert "hasAny(tags, {exclude_tags:Array(String)})" in pred
    assert params["tags"] == ["a", "b"] and params["exclude_tags"] == ["wip"]


def test_excluded_tags_alone_keep_session_only_chunks() -> None:
    """A chunk with no memory parent carries no tag: an exclusion keeps it, where a
    required tag would drop it."""
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(tags=["t"], tags_soft=True, exclude_tags=["wip"]), params)
    assert _PARENT_IN not in pred
    assert "c.parent_memory_key NOT IN (SELECT memory_key" in pred
    assert params["exclude_tags"] == ["wip"] and "tags" not in params


def test_a_key_is_tested_among_the_rows_the_read_reaches() -> None:
    """Fails when a row outside the read's user, session or run decides a chunk: under
    `own_session` a row in another session that carries an excluded tag would leave out
    the caller's own chunks, and say through that whether such a row exists."""
    import re

    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    q = _q(tags=["t"], exclude_tags=["wip"], user_id="u1", session_id="s1", run_id="r1", agent="*")
    pred = _chunk_parent_pred(q, params)
    subqueries = re.findall(
        r"IN \(SELECT memory_key FROM loom\.memory_embeddings FINAL [^)]*", pred
    )
    assert len(subqueries) == 2
    for sub in subqueries:
        assert "user_id = {user_id:String}" in sub
        assert "session_id = {session_id:String}" in sub
        assert "run_id = {run_id:String}" in sub
    assert (params["user_id"], params["session_id"], params["run_id"]) == ("u1", "s1", "r1")
    spanning = _chunk_parent_pred(_q(exclude_tags=["wip"], session_ids=["s1", "s2"]), {})
    assert "session_id IN {session_ids:Array(String)}" in spanning
    unbounded = _chunk_parent_pred(_q(exclude_tags=["wip"], agent="*"), {})
    (sub,) = re.findall(
        r"IN \(SELECT memory_key FROM loom\.memory_embeddings FINAL [^)]*", unbounded
    )
    assert "user_id" not in sub and "session_id" not in sub and "run_id" not in sub


def test_cross_agent_read_has_no_agent_term() -> None:
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    params: dict[str, Any] = {}
    pred = _chunk_parent_pred(_q(tags=["t"], agent="*"), params)
    assert "agent =" not in pred and "agent" not in params


def test_duplicates_admitted_only_when_asked() -> None:
    from server.memory.app.retrieval.chunks import _chunk_parent_pred

    strict = _chunk_parent_pred(_q(tags=["t"]), {})
    loose = _chunk_parent_pred(_q(tags=["t"], include_duplicates=True), {})
    assert "'duplicate'" not in strict and "'duplicate'" in loose


@pytest.mark.asyncio
async def test_a_session_bound_read_gates_both_stages_on_the_session() -> None:
    # An own_session read scope pins session_id; the chunk table carries the
    # column, so another session's transcript never reaches the leg.
    (sql1, p1), (sql2, p2) = await _both_stages(_q(session_id="s1"))
    for sql, params in ((sql1, p1), (sql2, p2)):
        assert "AND c.session_id = {session_id:String}" in sql
        assert params["session_id"] == "s1"
    (sql1, p1), (_sql2, _p2) = await _both_stages(_q(session_ids=["s1", "s2"]))
    assert "AND c.session_id IN {session_ids:Array(String)}" in sql1
    assert p1["session_ids"] == ["s1", "s2"]


@pytest.mark.asyncio
async def test_no_session_bound_leaves_the_leg_unsessioned() -> None:
    (sql1, p1), (sql2, _p2) = await _both_stages(_q())
    assert "c.session_id = {session_id" not in sql1 + sql2
    assert "session_id" not in p1


@pytest.mark.parametrize(
    "bounds",
    [
        {},
        {"user_id": "u1"},
        {"session_id": "s1", "session_ids": ["s1", "s2"]},
        {"run_id": "r1", "tags": ["t"]},
    ],
)
def test_the_neighbour_fallback_binds_every_parameter_its_predicate_names(
    bounds: dict[str, Any],
) -> None:
    """The third statement (an anchor stage 2 did not prefetch) carries the leg's identity
    and parent predicates; every placeholder they name must be bound, or the statement
    fails and the anchors lose their neighbour windows."""
    import re

    from server.memory.app.retrieval.chunks import _chunk_neighbor_sql

    q = _q(query_text="alpha beta", **bounds)
    params: dict[str, Any] = {"q": q.query_vec, "org": q.org, "ns": q.namespace, "model": "m"}
    params["chunk_limit"] = 30  # stage-only keys stay out of the neighbour statement
    sql, bound = _chunk_neighbor_sql([("s1", 3)], q=q, base_params=params)
    named = set(re.findall(r"\{(\w+):", sql))
    assert named <= set(bound), named - set(bound)
    assert "chunk_limit" not in bound
    assert _KEYED + "((session_id = {ns0:String}" in " ".join(sql.split())


@pytest.mark.asyncio
async def test_only_a_statement_that_names_its_chunks_reads_their_parents_by_key() -> None:
    """Stage 1 does not know its chunks before the read; each branch of stage 2 names its own."""
    (sql1, _), (sql2, _) = await _both_stages(_q(query_text="alpha beta"))
    sql2 = " ".join(sql2.split())
    assert _KEYED not in sql1
    assert sql2.count(_KEYED) == 2
    assert _KEYED + "(session_id, chunk_index) IN arrayZip({cand_sess:" in sql2
    assert _KEYED + "(session_id, chunk_index) IN arrayZip({nb_sess:" in sql2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "flag,status",
    [
        ("include_duplicates", "duplicate"),
        ("include_superseded", "superseded"),
        ("include_proposed", "proposed"),
    ],
)
async def test_default_parent_status_gate_respects_explicit_include_flags(flag, status) -> None:
    for enabled in (False, True):
        (sql1, _), (sql2, _) = await _both_stages(_q(**{flag: enabled}))
        for sql in (sql1, sql2):
            assert _PARENT_NOT_IN in sql
            assert (f"'{status}'" in sql) is enabled


@pytest.mark.asyncio
async def test_hard_tag_lookup_cannot_replace_the_known_parents_status_gate() -> None:
    (sql1, _), (sql2, _) = await _both_stages(_q(tags=["topic"]))
    for sql in (sql1, sql2):
        assert _PARENT_NOT_IN in sql
        assert _PARENT_IN in sql
