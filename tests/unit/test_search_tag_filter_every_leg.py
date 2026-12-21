"""The hard tag filter holds on every fused leg.

Under `search_mode=rrf` the anchor pool, the key-match arm, the digest
descent and the query-neighbour leg carry the fact leg's `hasAny(e.tags, …)`
too: every fact-table leg spells the same predicate from one helper and selects the row's tags; a post-fusion belt
drops any memory row that still lacks the filter and says so on
`retrieval_work.tag_filter_dropped`. `tags_every` makes it `hasAll`, and
`exclude_tags` adds `NOT hasAny(…)`, hard under `tags_soft` too. A request with
no hard filter — or a soft one — issues the statements it always did and gets
the payload it always got.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.app.search_tag_filter as tag_belt
from server.core.tag_sql import TagFilter, tag_where, tags_match
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.retrieval.pool import ChunkId, SetChunkRow, fold_set_chunks
from server.memory.app.search import assemble, payload
from server.memory.app.search.assemble import _drop_excluded_and_duplicates
from server.memory.app.search.payload import _fill_hit_tags
from server.memory.app.search.sql import (
    _anchor_pool_where,
    _digest_descent_where,
    _key_match_where,
    anchor_pool_sql,
    digest_descent_sql,
    key_match_component_sql,
    key_match_sql,
)
from server.memory.app.search.tiers import _prepend_anchor, _prepend_recent
from server.memory.app.search.vector_legs import _stamp_row_fields
from server.memory.app.search_tag_filter import stamp_row_tags, tagged_row_hit
from server.memory.domain.search_sql import _build_where, hard_tag_filter, hard_tag_where
from server.memory.domain.search_types import SearchHit, SearchQuery

TAG = "hasAny(e.tags, {tags:Array(String)})"
EVERY = "hasAll(e.tags, {tags:Array(String)})"
EXCLUDED = "NOT hasAny(e.tags, {exclude_tags:Array(String)})"


def _inp(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "*",
        "run_id": "",
        "tags": [],
        "tags_soft": False,
        "tags_every": False,
        "exclude_tags": [],
        "include_duplicates": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


# --------------------------------------------------------------------- helper


def test_hard_tag_filter_is_the_request_tags_unless_soft() -> None:
    assert hard_tag_filter(_inp(tags=["a", "", "b"])) == TagFilter(("a", "b"), "exact_any")
    assert hard_tag_filter(_inp(tags=["a"], tags_soft=True)) is None
    assert hard_tag_filter(_inp(tags=None)) is None
    assert hard_tag_filter(_inp()) is None
    assert hard_tag_filter(_inp(tags=["a", "b"], tags_every=True)) == TagFilter(
        ("a", "b"), "exact_all"
    )
    # tags_every alone names no tag to require
    assert hard_tag_filter(_inp(tags_every=True)) is None


def test_excluded_tags_are_hard_whatever_tags_soft_says() -> None:
    assert hard_tag_filter(_inp(exclude_tags=["wip", ""])) == TagFilter((), "exact_any", ("wip",))
    assert hard_tag_filter(_inp(tags=["a"], tags_soft=True, exclude_tags=["wip"])) == TagFilter(
        (), "exact_any", ("wip",)
    )
    assert hard_tag_filter(_inp(tags=["a"], exclude_tags=["wip"])) == TagFilter(
        ("a",), "exact_any", ("wip",)
    )


def test_hard_tag_where_spells_the_fact_leg_clause() -> None:
    params: dict[str, Any] = {}
    assert hard_tag_where(_inp(tags=["x"]), params) == [TAG] and params == {"tags": ["x"]}
    params = {}
    assert hard_tag_where(_inp(tags=["x"]), params, alias="") == [
        "hasAny(tags, {tags:Array(String)})"
    ]
    params = {}
    assert hard_tag_where(_inp(tags=["x", "y"], tags_every=True, exclude_tags=["z"]), params) == [
        f"({EVERY} AND {EXCLUDED})"
    ]
    assert params == {"tags": ["x", "y"], "exclude_tags": ["z"]}
    params = {}
    assert hard_tag_where(_inp(exclude_tags=["z"]), params) == [EXCLUDED]
    assert params == {"exclude_tags": ["z"]}
    params = {}
    assert hard_tag_where(_inp(), params) == [] and params == {}
    # the fact leg's own WHERE renders the identical text (shapes unchanged)
    q = dict(
        org="o",
        namespace="n",
        scope="private",
        agent="a",
        embedding_model="m",
        query_vec=[0.0],
        top_k=5,
    )
    where, params = _build_where(SearchQuery(**q, tags=["x"]))
    assert TAG in where and params["tags"] == ["x"]
    where, params = _build_where(
        SearchQuery(**q, tags=["x"], tags_soft=True, tags_every=True, exclude_tags=["z"])
    )
    assert EXCLUDED in where and params["exclude_tags"] == ["z"] and "tags" not in params


def test_tags_match_keeps_the_rows_each_filter_names_and_tag_where_reads_its_column() -> None:
    """The in-process check keeps the rows each match mode names; the SQL predicate reads
    the column it is handed, for an exact match as for a folded one."""
    rows = [(), ("a",), ("b",), ("a", "b"), ("a", "z"), ("A", "B")]
    filters = [
        TagFilter(("a", "b"), "exact_any"),
        TagFilter(("a", "b"), "exact_all"),
        TagFilter(("a",), "exact_any", ("z",)),
        TagFilter((), "exact_any", ("z",)),
        TagFilter(("a", "b"), "folded_all"),
        TagFilter((), "folded_any", ("Z",)),
    ]
    kept = {f: [r for r in rows if tags_match(f, r)] for f in filters}
    assert kept == {
        filters[0]: [("a",), ("b",), ("a", "b"), ("a", "z")],
        filters[1]: [("a", "b")],
        filters[2]: [("a",), ("a", "b")],
        filters[3]: [(), ("a",), ("b",), ("a", "b"), ("A", "B")],
        filters[4]: [("a", "b"), ("A", "B")],
        filters[5]: [(), ("a",), ("b",), ("a", "b"), ("A", "B")],
    }
    params: dict[str, Any] = {}
    assert tag_where(filters[4], params, "head_tags") == (
        "hasAll(arrayMap(t -> lowerUTF8(t), head_tags), "
        "arrayMap(t -> lowerUTF8(t), {tags:Array(String)}))"
    )
    # an exact match reads the column it is given, not a bare `tags`
    assert tag_where(filters[0], params, "head_tags") == "hasAny(head_tags, {tags:Array(String)})"
    with pytest.raises(ValueError):
        TagFilter((), "exact_any")


# ----------------------------------------------------------------- the legs


def test_anchor_pool_where_carries_the_hard_tag_filter() -> None:
    params: dict[str, Any] = {}
    parts = _anchor_pool_where(_inp(tags=["subsystem:Storages"]), params)
    assert TAG in parts and params["tags"] == ["subsystem:Storages"]
    params = {}
    parts = _anchor_pool_where(_inp(tags=["subsystem:Storages"], tags_soft=True), params)
    assert TAG not in parts and "tags" not in params
    params = {}
    parts = _anchor_pool_where(_inp(), params)
    assert TAG not in parts and "tags" not in params
    # the statement selects the row's tags so the belt needs no second read
    assert "e.tags AS tags" in anchor_pool_sql(" AND ".join(parts), 30)


def test_key_match_where_carries_the_hard_tag_filter_and_the_statements_select_tags() -> None:
    params: dict[str, Any] = {}
    where = _key_match_where(_inp(tags=["kind:lesson"], agent="bot", run_id="r1"), params)
    assert TAG in where and params["tags"] == ["kind:lesson"]
    assert "(e.agent = {agent:String} OR e.scope = 'shared')" in where and params["agent"] == "bot"
    assert "e.run_id = {run_id:String}" in where and params["run_id"] == "r1"
    params = {}
    assert TAG not in _key_match_where(_inp(tags=["kind:lesson"], tags_soft=True), params)
    assert TAG not in _key_match_where(_inp(), params)
    where_sql = " AND ".join(where)
    assert "e.tags AS tags" in key_match_sql(where_sql)
    # the component statement's inner projection must expose `tags` for the
    # outer predicate to read
    comp = key_match_component_sql(where_sql)
    assert "tombstoned_at, status, tags," in comp and TAG in comp


def test_digest_descent_where_carries_the_hard_tag_filter() -> None:
    params: dict[str, Any] = {}
    where = _digest_descent_where(_inp(tags=["t1", "t2"], agent="bot"), params)
    assert "hasAny(tags, {tags:Array(String)})" in where and params["tags"] == ["t1", "t2"]
    assert "(agent = {agent:String} OR scope = 'shared')" in where
    params = {}
    where = _digest_descent_where(_inp(), params)
    assert not any("hasAny(tags" in w for w in where) and "tags" not in params
    sql = digest_descent_sql(" AND ".join(where))
    assert "toString(created_at) AS created_at,\n                       tags" in sql


@pytest.mark.asyncio
async def test_lexical_union_pool_selects_the_rows_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.retrieval import side_legs as ms

    class _CH:
        def __init__(self) -> None:
            self.sql = ""

        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            self.sql = sql
            return [
                {
                    "agent": "a",
                    "user_id": "-",
                    "memory_key": "k1",
                    "memory_type": "semantic",
                    "content_excerpt": "grace hash join",
                    "status": "active",
                    "version": 1,
                    "distance": 0.3,
                    "lex_score": 2.0,
                    "temporal_anchor": "",
                    "temporal_confidence": 0.0,
                    "valid_at": "",
                    "source_resource_id": "",
                    "source_class": "",
                    "verified": 0,
                    "session_id": "",
                    "tags": ["subsystem:SQL"],
                }
            ]

    ch = _CH()
    q = SearchQuery(
        org="o",
        namespace="n",
        scope="private",
        agent="a",
        embedding_model="m",
        query_vec=[0.0],
        top_k=5,
        query_text="grace hash join",
        tags=["subsystem:SQL"],
    )
    hits = await ms._lexical_recall_fallback(ch, q, limit=50, max_distance=0.9)
    assert "e.tags AS tags" in ch.sql and TAG in ch.sql
    assert hits[0].tags == ["subsystem:SQL"]


# ------------------------------------------------------------------ the belt


# The writer of a row the point read finds: (agent, user_id, session_id).
WRITER = ("a", "-", "-")


def _hit(key: str, source: str = "fact", row_tags: list[str] | None = None) -> _MemorySearchHit:
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=key,
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
        source=source,
        namespace="ns",
    )
    if row_tags is not None:
        stamp_row_tags(hit, row_tags)
    return hit


def test_row_tags_ride_privately_and_never_on_the_wire() -> None:
    hit = _hit("k", row_tags=["a"])
    assert hit._row_tags == ("a",)
    assert "tags" not in hit.model_dump() and "_row_tags" not in hit.model_dump()
    assert tagged_row_hit(_hit("k", "fact")) and tagged_row_hit(_hit("k", "anchor"))
    for source in (
        "chunk",
        "summary",
        "entity_summary",
        "observation",
        "derived",
        "computed",
        "record",
    ):
        assert not tagged_row_hit(_hit("k", source))
    assert not tagged_row_hit(_hit("chunk:s:1", "fact"))


@pytest.mark.asyncio
async def test_belt_is_a_no_op_without_a_hard_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(*a: Any, **k: Any) -> dict[Any, Any]:
        raise AssertionError("no read without a hard filter")

    monkeypatch.setattr(tag_belt, "read_row_tags", _boom)
    hits = [_hit("k1"), _hit("k2", row_tags=["x"])]
    work: dict[str, Any] = {}
    assert await tag_belt.enforce_hard_tag_filter(hits, _inp(), work, ["ns"]) is hits
    assert work == {}
    assert (
        await tag_belt.enforce_hard_tag_filter(hits, _inp(tags=["x"], tags_soft=True), work, ["ns"])
        is hits
    )
    assert work == {}


@pytest.mark.asyncio
async def test_belt_drops_a_fused_row_lacking_the_tag_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[list[str]] = []

    async def _read(org: str, nss: list[str], keys: list[str]) -> tag_belt.RowTags:
        reads.append(sorted(keys))
        return {
            ("ns", "unknown_ok"): {WRITER: ("subsystem:Storages",)},
            ("ns", "unknown_leak"): {WRITER: ("subsystem:General",)},
        }

    monkeypatch.setattr(tag_belt, "read_row_tags", _read)
    hits = [
        _hit("fact_ok", row_tags=["subsystem:Storages", "kind:finding"]),
        _hit("anchor_leak", "anchor", row_tags=["subsystem:General"]),
        _hit("unknown_ok"),  # no leg stamped it: point-read
        _hit("unknown_leak"),
        _hit("chunk:s:1", "chunk"),  # not a tagged row: never judged
        _hit("summary:s", "summary"),
    ]
    work: dict[str, Any] = {}
    kept = await tag_belt.enforce_hard_tag_filter(
        hits, _inp(tags=["subsystem:Storages"]), work, ["ns"]
    )
    assert [x.memory_key for x in kept] == ["fact_ok", "unknown_ok", "chunk:s:1", "summary:s"]
    assert work == {"tag_filter_dropped": 2}
    # only the unstamped rows were read, once
    assert reads == [["unknown_leak", "unknown_ok"]]
    # the read stamped them, so a second pass reads nothing
    kept2 = await tag_belt.enforce_hard_tag_filter(
        kept, _inp(tags=["subsystem:Storages"]), work, ["ns"]
    )
    assert len(reads) == 1 and kept2 == kept and work == {"tag_filter_dropped": 2}


@pytest.mark.asyncio
async def test_belt_fails_open_on_the_read_and_counts_the_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _read(*a: Any, **k: Any) -> tag_belt.RowTags:
        raise RuntimeError("ch down")

    monkeypatch.setattr(tag_belt, "read_row_tags", _read)
    hits = [_hit("stamped_leak", row_tags=["other"]), _hit("unknown")]
    work: dict[str, Any] = {}
    kept = await tag_belt.enforce_hard_tag_filter(hits, _inp(tags=["x"]), work, ["ns"])
    assert [x.memory_key for x in kept] == ["unknown"]
    assert work == {"tag_filter_dropped": 1, "tag_filter_unverified": 1}


@pytest.mark.asyncio
async def test_belt_judges_a_hit_on_its_own_writers_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """One key live under two writers: the belt judges a hit on the row of the writer it
    names, and drops one that names none, since the writers' tags differ; it stamps only
    tags it knows."""
    other = ("b", "-", "-")

    async def _read(org: str, nss: list[str], keys: list[str]) -> tag_belt.RowTags:
        return {("ns", "k"): {WRITER: ("subsystem:General",), other: ("subsystem:Storages",)}}

    monkeypatch.setattr(tag_belt, "read_row_tags", _read)
    mine, theirs, nameless = _hit("k"), _hit("k"), _hit("k")
    mine._row_identity, theirs._row_identity = other, WRITER
    work: dict[str, Any] = {}
    kept = await tag_belt.enforce_hard_tag_filter(
        [mine, theirs, nameless], _inp(tags=["subsystem:Storages"]), work, ["ns"]
    )
    assert kept == [mine] and work == {"tag_filter_dropped": 2}
    assert (mine._row_tags, theirs._row_tags, nameless._row_tags) == (
        ("subsystem:Storages",),
        ("subsystem:General",),
        None,
    )


# -------------------------------------------------- the wire hits are stamped


def test_leg_hits_are_stamped_with_the_rows_tags() -> None:
    leg = SimpleNamespace(tags=["a", "b"])
    wire = _stamp_row_fields(leg, _hit("k", "fact"))
    assert wire._row_tags == ("a", "b")
    # a chunk hit reads no tags and stays unstamped
    assert _stamp_row_fields(leg, _hit("chunk:s:1", "chunk"))._row_tags is None
    # a leg that read an untagged row stamps the empty tuple (known, empty)
    assert _stamp_row_fields(SimpleNamespace(tags=[]), _hit("k", "anchor"))._row_tags == ()


@pytest.mark.asyncio
async def test_include_tags_fill_uses_the_stamped_tags_without_a_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom(*a: Any, **k: Any) -> dict[Any, Any]:
        raise AssertionError("stamped rows need no point read")

    monkeypatch.setattr(payload, "_read_row_tags", _boom)
    hits = [_hit("k1", row_tags=["kind:lesson"]), _hit("k2", row_tags=[])]
    filled = await _fill_hit_tags(hits, _inp(include_tags=True), ["ns"])
    assert filled == 1 and hits[0].tags == ["kind:lesson"] and hits[1].tags == []


@pytest.mark.asyncio
async def test_tiers_pass_the_hard_filter_only_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.memory.store as repo

    calls: list[dict[str, Any]] = []

    async def fake_list(ident: Any, **kw: Any) -> list[Any]:
        calls.append(dict(kw))
        return []

    monkeypatch.setattr(repo, "list_by_namespace", fake_list)
    base = dict(org="o", namespace="ns", agent="*", user_id="-", session_id="-", run_id="", top_k=3)
    await _prepend_recent([], SimpleNamespace(recent_first=1, **base), {}, work={})
    assert calls[-1]["tag_filter"] is None
    await _prepend_recent(
        [], SimpleNamespace(recent_first=1, tags=["x"], tags_soft=False, **base), {}, work={}
    )
    # memory.search's exact match, not memory.list's any-case one.
    assert calls[-1]["tag_filter"] == TagFilter(("x",), "exact_any")
    await _prepend_anchor(
        [], SimpleNamespace(anchor_first=1, tags=["x"], tags_soft=True, **base), {}, work={}
    )
    assert calls[-1]["tag_filter"] is None


# ------------------------------------------ the two paths the replay found


def test_rrf_rebuild_keeps_the_rows_tags() -> None:
    """Under rrf the fused hits are rebuilt; a rebuild without `tags` would read
    as "no tags" and the belt would drop every rrf row."""
    from server.memory.app.retrieval.fusion import rrf_scores
    from server.memory.domain.search_types import SearchHit

    hit = SearchHit(
        memory_key="k",
        memory_type="semantic",
        content_excerpt="x",
        distance=0.2,
        rank_score=0.8,
        tags=["subsystem:Storages"],
        score_components={"lexical": 0.5, "semantic": 0.8},
    )
    assert rrf_scores([hit], w_lex=1.0) == [pytest.approx(2.0 / 61.0)]
    from server.memory.app.retrieval.fusion import _rerank_fact_pool
    from tests.unit.test_memory_search_service import _q

    (fused,) = _rerank_fact_pool([hit], _q(search_mode="rrf", query_text="x"))
    assert fused.tags == ["subsystem:Storages"]


def test_canonical_substitute_is_stamped_with_its_own_tags() -> None:
    """A duplicate's canonical is seated in its slot; that row came through
    no leg's WHERE (a `resolved_from` row), so the belt must judge the
    canonical's tags, not the duplicate's."""
    from server.memory.app.served_duplicates import _substitute
    from server.memory.store.dedup import CanonicalRow

    dup = _hit("lesson_dup", row_tags=["subsystem:SQL"])
    canon = _substitute(
        dup,
        CanonicalRow.from_row(
            {
                "memory_key": "finding_canon",
                "memory_type": "semantic",
                "value": "v",
                "version": 3,
                "tags": ["subsystem:General", "plane:finding"],
            }
        ),
        "ns",
    )
    assert canon.memory_key == "finding_canon" and canon.resolved_from == "lesson_dup"
    assert canon._row_tags == ("subsystem:General", "plane:finding")
    assert dup._row_tags == ("subsystem:SQL",)


@pytest.mark.asyncio
async def test_belt_runs_after_the_duplicate_substitution(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    async def fake_hide(ctx: Any) -> None:
        order.append("hide")
        ctx.all_hits = [_hit("finding_canon", row_tags=["subsystem:General"])] + ctx.all_hits

    async def fake_belt(
        hits: list[Any], input: Any, work: dict[str, Any], nss: list[str]
    ) -> list[Any]:
        order.append("belt")
        assert [x.memory_key for x in hits] == ["finding_canon", "k1"]
        return [x for x in hits if x.memory_key != "finding_canon"]

    monkeypatch.setattr(assemble, "hide_pool_duplicates", fake_hide)
    monkeypatch.setattr(assemble, "_enforce_hard_tag_filter", fake_belt)
    monkeypatch.setattr(assemble, "_drop_excluded_keys", lambda ctx: order.append("exclude"))
    ctx = SimpleNamespace(
        all_hits=[_hit("k1", row_tags=["subsystem:SQL"])],
        input=_inp(tags=["subsystem:SQL"]),
        actual_work={},
        namespaces=["ns"],
    )
    await _drop_excluded_and_duplicates(ctx)
    assert order == ["exclude", "hide", "belt"]
    assert [x.memory_key for x in ctx.all_hits] == ["k1"]


@pytest.mark.asyncio
async def test_ask_injection_legs_are_held_to_the_hard_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ask's own legs (identifier injection, bridge completion, entity
    follow, mention chunks, time-window turns) prepend rows read by facet,
    substring or session, never by the request's tags; the belt runs after
    the last of them (one stage earlier lets untagged rows through)."""
    from server.memory.app import ask as ma
    from server.memory.app.ask import abstain, pool

    reads: list[list[str]] = []

    async def _read(org: str, nss: list[str], keys: list[str]) -> tag_belt.RowTags:
        reads.append(sorted(keys))
        return {
            ("ns", "injected_ok"): {WRITER: ("subsystem:MergeTree",)},
            ("ns", "injected_leak"): {WRITER: ("kind:observation",)},
        }

    monkeypatch.setattr(tag_belt, "read_row_tags", _read)
    ranked = [
        _hit("injected_ok"),
        _hit("injected_leak"),
        _hit("fact_ok", row_tags=["subsystem:MergeTree"]),
    ]
    out = await pool._tag_belt(ranked, _inp(tags=["subsystem:MergeTree"]))
    assert [x.memory_key for x in out] == ["injected_ok", "fact_ok"]
    assert reads == [["injected_leak", "injected_ok"]]
    # no hard filter: nothing is read or dropped
    out = await pool._tag_belt(list(ranked), _inp())
    assert [x.memory_key for x in out] == ["injected_ok", "injected_leak", "fact_ok"]
    assert len(reads) == 1
    # the belt sits after the last row-adding step of the ask
    import inspect

    from server.memory.app.ask import pipeline

    src = inspect.getsource(ma.ask)
    fill = inspect.getsource(pipeline._fill_pool)
    # the mention-time turns are the last rows the injection phase adds
    assert "_mention_window_chunks(" in inspect.getsource(pool._inject_named_evidence)
    assert fill.index("_tag_belt(") > fill.index("_inject_named_evidence(")
    assert "abstention flows through" in inspect.getsource(abstain._early_answer)
    assert src.index("_fill_pool(") < src.index("_early_answer(")


def _made_from_set_chunk(row_tags: tuple[str, ...]) -> _MemorySearchHit:
    chunk = SearchHit(
        memory_key="chunk:memory.set:k:0",
        memory_type="episodic",
        content_excerpt="a passage",
        distance=0.2,
        source="chunk",
        parent_memory_key="k",
        identity=("a", "u", "memory.set:k"),
        chunk_sha256="sha",
    )
    rows = {ChunkId("a", "u", "k", 0, "sha"): SetChunkRow(("a", "u", "s1"), 3, row_tags)}
    (made,) = fold_set_chunks([chunk], rows)
    return _stamp_row_fields(made, _hit("k"))


@pytest.mark.asyncio
async def test_a_hit_made_from_a_set_chunk_is_judged_by_its_own_row() -> None:
    # fold -> stamp -> belt: the row's tags ride from the set-chunk read, so no key read
    tagged, untagged = _made_from_set_chunk(("kind:lesson",)), _made_from_set_chunk(())
    assert tagged._row_tags == ("kind:lesson",)
    work: dict[str, Any] = {}
    kept = await tag_belt.enforce_hard_tag_filter(
        [tagged, untagged], _inp(tags=["kind:lesson"]), work, ["ns"]
    )
    assert kept == [tagged] and work == {"tag_filter_dropped": 1}


# ------------------------------------------- every tag, and the excluded tags


def test_the_legs_carry_every_tag_and_the_excluded_tags() -> None:
    inp = _inp(tags=["a", "b"], tags_every=True, exclude_tags=["wip"])
    both = f"({EVERY} AND {EXCLUDED})"
    params: dict[str, Any] = {}
    assert both in _anchor_pool_where(inp, params)
    assert params["tags"] == ["a", "b"] and params["exclude_tags"] == ["wip"]
    params = {}
    assert both in _key_match_where(inp, params)
    params = {}
    bare = "(hasAll(tags, {tags:Array(String)}) AND NOT hasAny(tags, {exclude_tags:Array(String)}))"
    assert bare in _digest_descent_where(inp, params)
    # under tags_soft the excluded tags stay hard; the boosted tags bind nothing here
    params = {}
    parts = _anchor_pool_where(_inp(tags=["a"], tags_soft=True, exclude_tags=["wip"]), params)
    assert EXCLUDED in parts and TAG not in parts and params == {"exclude_tags": ["wip"]}


@pytest.mark.asyncio
async def test_belt_holds_every_tag_and_drops_an_excluded_one() -> None:
    hits = [
        _hit("both", row_tags=["a", "b"]),
        _hit("one", row_tags=["a"]),
        _hit("both_wip", row_tags=["a", "b", "wip"]),
        _hit("chunk:s:1", "chunk"),
    ]
    work: dict[str, Any] = {}
    kept = await tag_belt.enforce_hard_tag_filter(
        hits, _inp(tags=["a", "b"], tags_every=True, exclude_tags=["wip"]), work, ["ns"]
    )
    assert [x.memory_key for x in kept] == ["both", "chunk:s:1"]
    assert work == {"tag_filter_dropped": 2}
    # the exclusion alone, under soft tags: only the excluded row goes
    work = {}
    kept = await tag_belt.enforce_hard_tag_filter(
        hits, _inp(tags=["c"], tags_soft=True, exclude_tags=["wip"]), work, ["ns"]
    )
    assert [x.memory_key for x in kept] == ["both", "one", "chunk:s:1"]
    assert work == {"tag_filter_dropped": 1}


@pytest.mark.asyncio
async def test_tiers_pass_every_tag_and_the_excluded_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.memory.store as repo

    calls: list[dict[str, Any]] = []

    async def fake_list(ident: Any, **kw: Any) -> list[Any]:
        calls.append(dict(kw))
        return []

    monkeypatch.setattr(repo, "list_by_namespace", fake_list)
    base = dict(org="o", namespace="ns", agent="*", user_id="-", session_id="-", run_id="", top_k=3)
    asked = dict(tags=["x", "y"], tags_soft=False, tags_every=True, exclude_tags=["wip"])
    await _prepend_recent([], SimpleNamespace(recent_first=1, **asked, **base), {}, work={})
    assert calls[-1]["tag_filter"] == TagFilter(("x", "y"), "exact_all", ("wip",))
    await _prepend_anchor(
        [],
        SimpleNamespace(anchor_first=1, tags=[], tags_soft=False, exclude_tags=["wip"], **base),
        {},
        work={},
    )
    assert calls[-1]["tag_filter"] == TagFilter((), "exact_any", ("wip",))


def test_tags_every_with_tags_soft_is_refused() -> None:
    from pydantic import ValidationError

    from server.memory.api.models_search import MemorySearchInput

    base = dict(org="o", namespace="ns", query="q")
    with pytest.raises(ValidationError, match="tags_every"):
        MemorySearchInput(**base, tags=["a"], tags_every=True, tags_soft=True)
    ok = MemorySearchInput(**base, tags=["a"], tags_soft=True, exclude_tags=["wip"])
    assert ok.exclude_tags == ["wip"] and not ok.tags_every
    with pytest.raises(ValidationError):
        MemorySearchInput(**base, exclude_tags=[f"t{i}" for i in range(65)])


def test_an_exclusion_narrows_the_search_so_an_empty_answer_is_no_gap() -> None:
    from server.knowledge.app.gaps import filtered
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.output import _HARD_FILTERS

    base = dict(org="o", namespace="ns", query="q")
    assert filtered(MemorySearchInput(**base, exclude_tags=["wip"]), _HARD_FILTERS)
    assert not filtered(MemorySearchInput(**base, tags_every=True), _HARD_FILTERS)


def test_a_blank_tag_is_dropped_where_the_request_is_read() -> None:
    """A blank tag filters no statement, so the request reads without it: it narrows no
    search, which records a gap, runs the records leg and the term leg as an untagged
    search does, and a trace reads the same. Fails when `tags: [""]` or
    `exclude_tags: [""]` still counts as a filter the statements do not apply."""
    from server.knowledge.app.gaps import filtered
    from server.memory.api.models_search import MemorySearchInput, MemorySearchTraceInput
    from server.memory.app.search.filters import read_filters
    from server.memory.app.search.output import _HARD_FILTERS

    base = dict(org="o", namespace="ns", query="q")
    some = MemorySearchInput(**base, tags=["", "kind:decision"], exclude_tags=["wip", ""])
    assert (some.tags, some.exclude_tags) == (["kind:decision"], ["wip"])
    for model in (MemorySearchInput, MemorySearchTraceInput):
        blank = model(**base, tags=[""], exclude_tags=[""])
        assert (blank.tags, blank.exclude_tags) == ([], [])
        assert not filtered(blank, _HARD_FILTERS)
        assert (read_filters(blank)["tags"], read_filters(blank)["exclude_tags"]) == ([], [])


# ------------------------------------------------- side legs off the fact table

WHOLE = TagFilter(("retry", "billing"), "exact_all", ("wip",))


class _StubCH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        return []


def _holds_the_filter(sql: str, params: dict[str, Any]) -> bool:
    return (
        "hasAll(tags, {tags:Array(String)})" in sql
        and "NOT hasAny(tags, {exclude_tags:Array(String)})" in sql
        and params["tags"] == ["retry", "billing"]
        and params["exclude_tags"] == ["wip"]
    )


async def test_the_observation_and_date_difference_read_only_the_kept_rows() -> None:
    """Fails when the current-state observation or a date-difference operand is read from
    a row the hard tag filter leaves out: neither hit is a memory row, so the belt never
    judges it, and its statement is the only place the filter holds."""
    from server.memory.app.retrieval import derived

    ch = _StubCH()
    await derived.fetch_current_state_observation(
        ch,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["employer"],
        tag_filter=WHOLE,
    )
    await derived._resolve_operand_event_date(
        ch,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        operand_vec=[0.1],
        embedding_model="m",
        tag_filter=WHOLE,
    )
    assert [_holds_the_filter(sql, params) for sql, params in ch.calls] == [True, True]
    unfiltered = _StubCH()
    await derived._resolve_operand_event_date(
        unfiltered,
        org="o",
        namespace="ns",
        agent="bot",
        user_id="u",
        operand_vec=[0.1],
        embedding_model="m",
    )
    sql, params = unfiltered.calls[0]
    assert "tags" not in params and "exclude_tags" not in params and "hasA" not in sql


async def test_the_search_hands_its_filter_to_the_observation_and_date_difference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.memory.app.retrieval as retrieval
    from server.memory.app.search import computed, side_legs

    seen: dict[str, Any] = {}

    async def _observation(*a: Any, **kw: Any) -> list[Any]:
        seen["observation"] = kw["tag_filter"]
        return []

    async def _diff(*a: Any, **kw: Any) -> None:
        seen["diff"] = kw["tag_filter"]

    async def _embed(*a: Any, **kw: Any) -> list[float]:
        return [0.1]

    monkeypatch.setattr(retrieval, "fetch_current_state_observation", _observation)
    monkeypatch.setattr(retrieval, "fetch_temporal_diff", _diff)
    monkeypatch.setattr(computed, "bounded_embed", _embed)
    inp = _inp(user_id="u", tags=["retry", "billing"], tags_every=True, exclude_tags=["wip"])
    inp.reviewed_only = False
    ctx = SimpleNamespace(
        input=inp,
        embedder=SimpleNamespace(model_name="m"),
        stated_value_update=True,
        namespaces=["ns"],
        query_vec=[0.1],
        entity_filter_by_ns={},
        effective_entity_filter=["employer"],
        temporal_diff_cache={},
        temporal_diff_spec={"operands": ["a", "b"], "to_observation": False},
        actual_work={"embedding_calls": 0},
        obs_date=None,
    )
    task = side_legs._launch_observation_leg(ctx)  # type: ignore[arg-type]
    assert task is not None
    await task
    await computed._maybe_temporal_diff(ctx)  # type: ignore[arg-type]
    assert seen == {"observation": WHOLE, "diff": WHOLE}


async def test_entity_summaries_do_not_open_under_a_hard_tag_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entity summary, written over rows of any tags, is served to a search
    that keeps only some tags or leaves one out."""
    import server.memory.app.retrieval as retrieval
    from server.memory.app.search import side_legs

    asked: list[str] = []

    async def _present(*a: Any, **kw: Any) -> list[str]:
        asked.append("present")
        return []

    monkeypatch.setattr(retrieval, "summary_entities_present", _present)

    def _ctx(**kw: Any) -> Any:
        inp = _inp(run_id=None, query="what about retries", **kw)
        inp.reviewed_only = False
        return SimpleNamespace(
            input=inp, embedder=None, namespaces=["ns"], effective_entity_filter=[]
        )

    for hard in ({"tags": ["retry"]}, {"exclude_tags": ["wip"]}):
        assert await side_legs._launch_entity_summary_leg(_ctx(**hard)) is None
    assert asked == []
    await side_legs._launch_entity_summary_leg(_ctx(tags=["retry"], tags_soft=True))
    assert asked == ["present"]


def test_no_derived_aggregate_answers_a_hard_tag_filter() -> None:
    """Fails when the count over derived records, which carry no tags, answers a search
    held to some tags: it counts records the filter would leave out."""
    from server.memory.app.search.computed import aggregate_refused

    def _asked(**kw: Any) -> SimpleNamespace:
        inp = _inp(**kw)
        inp.reviewed_only = False
        inp.since = inp.until = None
        return inp

    assert aggregate_refused(_asked(tags=["retry"]))
    assert aggregate_refused(_asked(exclude_tags=["wip"]))
    assert aggregate_refused(_asked(tags=["retry"], tags_soft=True, exclude_tags=["wip"]))
    assert not aggregate_refused(_asked(tags=["retry"], tags_soft=True))
    assert not aggregate_refused(_asked())


async def test_the_records_leg_does_not_run_under_an_exclusion() -> None:
    """Fails when a record is served under `exclude_tags`: a record carries no tags, so
    the leg cannot tell one whose memory row carries an excluded tag."""
    from server.memory.app.retrieval.side_legs import _search_memory_records

    def _q(**kw: Any) -> SearchQuery:
        return SearchQuery(
            org="o",
            namespace="ns",
            scope="private",
            agent="bot",
            embedding_model="m",
            query_vec=[0.1],
            top_k=10,
            query_text="deploy window",
            **kw,
        )

    ch = _StubCH()
    assert await _search_memory_records(ch, _q(exclude_tags=["wip"])) == []
    assert ch.calls == []
    await _search_memory_records(ch, _q())
    assert len(ch.calls) == 1


def test_the_request_fields_reach_the_search_query() -> None:
    """Fails when `read_filters` drops either field: the fact leg, the supplemental legs and
    memory.search_trace (which has no belt) build their query from it."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.filters import read_filters

    inp = MemorySearchInput(
        org="o",
        namespace="ns",
        agent="a",
        query="retries",
        tags=["retry", "billing"],
        tags_every=True,
        exclude_tags=["wip"],
    )
    fields = read_filters(inp)
    assert (fields["tags_every"], fields["exclude_tags"]) == (True, ["wip"])
    q = SearchQuery(
        org="o", namespace="ns", embedding_model="m", query_vec=[0.1], top_k=5, **fields
    )
    assert hard_tag_filter(q) == TagFilter(("retry", "billing"), "exact_all", ("wip",))
