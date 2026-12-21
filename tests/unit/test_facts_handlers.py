from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.domain.graph_quality import entity_spellings
from tests.unit.ch_fake import identity_answers_nothing


@pytest.fixture(autouse=True)
def _fresh_walk_memo(monkeypatch: pytest.MonkeyPatch) -> None:
    """A walk is remembered for a minute; each test
    walks afresh. The graph-write marks read as no write and nothing in flight, and the
    namespace's identity joins no name."""
    from server.memory.app import facts as _facts
    from server.memory.app import graph_write_marks

    _facts.reset_traverse_cache()

    async def _never_written(org: str, ns: str, *, wait_s: float) -> graph_write_marks.LastWrite:
        return graph_write_marks.LastWrite(written=None, started=datetime.now(UTC))

    monkeypatch.setattr(graph_write_marks, "last_write", _never_written)
    identity_answers_nothing(monkeypatch)


class StubCH:
    def __init__(self) -> None:
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.query_all_calls.append((sql, params or {}))
        return []


@pytest.mark.asyncio
async def test_facts_list_defaults_to_current_validity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)

    await facts_handlers.handle_facts_list(
        FactsListInput(org="clickhouse", namespace="ns", entity="user")
    )

    sql, params = ch.query_all_calls[0]
    # Half-open: a relation whose end is this second is not current.
    assert "(valid_to IS NULL OR valid_to > now())" in sql
    assert "as_of" not in params


@pytest.mark.asyncio
async def test_facts_related_as_of_uses_interval_containment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsRelatedInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    as_of = datetime(2024, 6, 1, tzinfo=UTC)

    await facts_handlers.handle_facts_related(
        FactsRelatedInput(
            org="clickhouse",
            namespace="ns",
            entity="user",
            as_of=as_of,
        )
    )

    sql, params = ch.query_all_calls[0]
    assert "valid_from IS NULL OR valid_from <= {as_of:DateTime}" in sql
    assert "valid_to IS NULL OR valid_to > {as_of:DateTime}" in sql
    assert params["as_of"] == as_of


@pytest.mark.asyncio
async def test_facts_traverse_defaults_edges_to_current_validity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)

    await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="clickhouse",
            namespace="ns",
            seed_entity="user",
        )
    )

    sql, params = ch.query_all_calls[0]
    assert "valid_to IS NULL OR valid_to > now()" in sql
    assert "as_of" not in params


@pytest.mark.asyncio
async def test_facts_traverse_seeds_an_error_name_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """The write side stores "error:Timeouts" as the node "error:timeouts"; the walk
    starts there, not at a singular "error:timeout"."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="clickhouse", namespace="ns", seed_entity="error:Timeouts")
    )
    assert ch.query_all_calls[0][1]["frontier"] == ["error:timeouts"]
    assert out.seed == "error:timeouts"


@pytest.mark.asyncio
async def test_facts_traverse_aggregates_edge_pairs_before_min_co_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """entity_edges holds one co_occur=1 row per observation, so the
    edge set must sum per (src, dst) pair and filter the pair total in
    HAVING — a raw-row WHERE filter makes min_co_occur > 1 match
    nothing on production-written graphs, and duplicate rows multiply
    recursion branches and evict distinct neighbors from the top-K trim.
    """
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)

    await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="clickhouse",
            namespace="ns",
            seed_entity="user",
            min_co_occur=2,
        )
    )

    sql, params = ch.query_all_calls[0]
    # Aggregating subquery: both edge directions unioned, summed per pair.
    assert "toUInt32(sum(co_occur)) AS pair_co_occur" in sql
    assert "GROUP BY src, dst" in sql
    assert "HAVING pair_co_occur >= {min_co:UInt32}" in sql
    assert params["min_co"] == 2
    # The aggregated pair total is what the hop selects (it becomes via_co_occur).
    assert "SELECT src, dst, relation, direction, pair_co_occur, provenance" in sql
    assert "co_occur AS via_co_occur" not in sql
    # The trim is part of the hop, not an outer pass.
    assert "LIMIT {top_k_per_hop:UInt32} BY src" in sql
    assert "WITH RECURSIVE" not in sql
    # No raw-row co_occur filter anywhere (it would apply per insert row).
    assert "AND co_occur >= {min_co:UInt32}" not in sql
    # Both directions remain org/namespace scoped.
    assert sql.count("entity_a AS src, entity_b AS dst") == 1
    assert sql.count("entity_b AS src, entity_a AS dst") == 1
    assert sql.count("org = {org:String}") >= 2


@pytest.mark.asyncio
async def test_facts_traverse_aggregation_preserves_as_of_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The validity predicate must filter raw edge rows BEFORE the sum,
    i.e. inside both UNION ALL legs of the aggregating subquery."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    as_of = datetime(2024, 6, 1, tzinfo=UTC)

    await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="clickhouse",
            namespace="ns",
            seed_entity="user",
            as_of=as_of,
        )
    )

    sql, params = ch.query_all_calls[0]
    assert params["as_of"] == as_of
    inner = sql.split("GROUP BY src, dst")[0]
    assert inner.count("valid_from IS NULL OR valid_from <= {as_of:DateTime}") == 2
    assert inner.count("valid_to IS NULL OR valid_to > {as_of:DateTime}") == 2


@pytest.mark.asyncio
async def test_facts_list_min_co_occur_filters_aggregate_via_having(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`co_occur` in facts.list's SELECT is the read-time sum() alias;
    filtering it in WHERE is rejected by ClickHouse with
    ILLEGAL_AGGREGATION, so min_co_occur must land in HAVING — and the
    HAVING must use the alias (repeating sum(co_occur) nests the
    aggregate after alias substitution, also ILLEGAL_AGGREGATION)."""
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)

    await facts_handlers.handle_facts_list(
        FactsListInput(org="clickhouse", namespace="ns", entity="user", min_co_occur=2)
    )

    sql, params = ch.query_all_calls[0]
    assert "HAVING co_occur >= {min_co:UInt32}" in sql
    assert "HAVING sum(co_occur)" not in sql
    assert params["min_co"] == 2
    where_part = sql.split("GROUP BY")[0]
    assert "min_co" not in where_part
    # HAVING must follow the GROUP BY it filters.
    assert sql.index("GROUP BY subject, relation, object") < sql.index("HAVING")


@pytest.mark.asyncio
async def test_facts_list_default_min_co_occur_adds_no_having(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)

    await facts_handlers.handle_facts_list(
        FactsListInput(org="clickhouse", namespace="ns", entity="user")
    )

    sql, params = ch.query_all_calls[0]
    assert "HAVING" not in sql
    assert "min_co" not in params


@pytest.mark.asyncio
async def test_facts_traverse_typed_walk_uses_triples_with_relation_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`relations` or `labeled` switches the edge set to loom.entity_triples,
    both directions, grouped by relation so a hop can report its label."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="clickhouse",
            namespace="ns",
            seed_entity="MergeTreeData",
            relations=["Modifies", "wait on by"],
        )
    )
    sql, params = ch.query_all_calls[0]
    assert "FROM loom.entity_triples" in sql and "FROM loom.entity_edges" not in sql
    assert (
        "SELECT subject AS src, object AS dst" in sql
        and "SELECT object AS src, subject AS dst" in sql
    )
    assert "'out' AS direction" in sql and "'in' AS direction" in sql
    assert "GROUP BY src, dst, relation, direction" in sql
    # labels canonicalised exactly as the write path stores them (facts.path does the same)
    assert (
        params["rels"]
        == [
            facts_handlers.query_relation("Modifies"),
            facts_handlers.query_relation("wait on by"),
        ]
        == ["modifi", "wait_on_by"]
    )
    assert "relation, 'out' AS direction" in sql and "relation, 'in' AS direction" in sql


@pytest.mark.asyncio
async def test_facts_traverse_default_walk_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="clickhouse", namespace="ns", seed_entity="user")
    )
    sql, params = ch.query_all_calls[0]
    assert "FROM loom.entity_edges" in sql and "entity_triples" not in sql
    assert "GROUP BY src, dst, relation, direction" in sql, "same aggregation shape, empty labels"
    assert "rels" not in params


async def _first_hop(monkeypatch: pytest.MonkeyPatch, walk: Any) -> tuple[str, dict[str, Any]]:
    """The statement and the parameters of `walk`'s first hop, read past the memo."""
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    await facts_handlers._handle_facts_traverse_uncached(walk)
    return ch.query_all_calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("labeled", [False, True])
async def test_a_blank_relation_is_no_relation_to_the_walk_or_its_memo(
    monkeypatch: pytest.MonkeyPatch, labeled: bool
) -> None:
    # Fails when a blank entry of `relations` makes the walk typed with no relation to
    # match (`relation IN []`) while the memo key leaves it out: that empty walk then
    # answers the walk sent without it for a minute, or the reverse.
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    plain, blank = (
        FactsTraverseInput(
            org="o", namespace="n", seed_entity="alice", labeled=labeled, relations=relations
        )
        for relations in ([], [" ", ""])
    )
    assert facts_handlers._traverse_key(blank) == facts_handlers._traverse_key(plain)
    assert await _first_hop(monkeypatch, blank) == await _first_hop(monkeypatch, plain)


@pytest.mark.asyncio
async def test_each_node_reports_the_window_of_the_edge_that_reached_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a node leaves out the validity window its hop read for the edge.
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    began, ends = datetime(2026, 1, 5, 9, 30, tzinfo=UTC), datetime(2027, 1, 5, tzinfo=UTC)
    windows = {"bob": (began, ends), "cara": (None, ends), "dev": (None, None)}

    class _WindowCH(_HopCH):
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            rows = await super().query_all(sql, params)
            return [
                r | dict(zip(("valid_from", "valid_to"), windows[str(r["dst"])], strict=True))
                for r in rows
            ]

    ch = _WindowCH({"alice": [("bob", 3), ("cara", 2)], "bob": [("dev", 1)]})
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="alice", max_hops=2)
    )
    assert {n.entity: (n.valid_from, n.valid_to) for n in out.nodes} == {
        "bob": ("2026-01-05T09:30:00.000Z", "2027-01-05T00:00:00.000Z"),
        "cara": ("", "2027-01-05T00:00:00.000Z"),
        "dev": ("", ""),
    }


@pytest.mark.asyncio
async def test_facts_traverse_colours_nodes_by_community(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every returned node carries its community from the latest
    entity_communities pass; unclustered entities read None."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    class _CH(StubCH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            self.query_all_calls.append((sql, params or {}))
            if "FROM loom.entity_communities" in sql:
                return [
                    {"entity": "user", "community_id": 0},
                    {"entity": "alice", "community_id": 1},
                ]
            if params and params.get("frontier") == ["user"]:
                return [
                    {
                        "src": "user",
                        "dst": "alice",
                        "relation": "",
                        "direction": "",
                        "pair_co_occur": 3,
                        "provenance": "",
                    },
                    {
                        "src": "user",
                        "dst": "zed",
                        "relation": "",
                        "direction": "",
                        "pair_co_occur": 1,
                        "provenance": "",
                    },
                ]
            return []

    ch = _CH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="clickhouse", namespace="ns", seed_entity="User")
    )
    assert out.seed_community_id == 0
    assert {n.entity: n.community_id for n in out.nodes} == {"alice": 1, "zed": None}
    lookup = [p for q, p in ch.query_all_calls if "FROM loom.entity_communities" in q][0]
    assert set(lookup["ents"]) == {"user", "alice", "zed"} and lookup["nss"] == ["ns"]


@pytest.mark.asyncio
async def test_traverse_seed_is_canonicalised_like_the_write_path(monkeypatch) -> None:
    """ "Alice's" must reach the rows written for "alice"; a bare lower() did
    not (facts.path already canonicalises both ends)."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    class _CH:
        def __init__(self) -> None:
            self.query_all_calls: list[tuple[str, dict]] = []

        async def query_all(self, sql: str, params: dict | None = None):
            self.query_all_calls.append((sql, params or {}))
            return []

    ch = _CH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    for raw, want in (
        ("Alice's", "alice"),
        ("The user", "user"),
        ("I", "user"),
        ("MergeTreeData", "mergetreedata"),
    ):
        ch.query_all_calls.clear()
        out = await facts_handlers.handle_facts_traverse(
            FactsTraverseInput(org="clickhouse", namespace="ns", seed_entity=raw)
        )
        assert out.seed == want
        # The first hop leaves from every spelling of the seed, the canonical form first.
        assert ch.query_all_calls[0][1]["frontier"] == entity_spellings(raw)
        assert entity_spellings(raw)[0] == want


@pytest.mark.asyncio
async def test_facts_list_source_fanout_keeps_final_and_maps_keys_onto_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This read keeps FINAL: on the all-key link table the streaming merge is
    cheaper in wall time than a GROUP BY (+1-3 ms, and 25/200 capped picks
    changed, for -1.6..-2.1x bytes). The shape is pinned so a byte-only
    rewrite re-measures first. Rows with keys reach `source_keys`."""
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers

    class _CH(StubCH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            self.query_all_calls.append((sql, params or {}))
            if "FROM loom.entity_triple_memories" in sql:
                return [
                    {
                        "subject": "alice",
                        "relation": "works_at",
                        "object": "acme",
                        "source_keys": ["k1", "k2"],
                    },
                ]
            return [
                {
                    "subject": "alice",
                    "relation": "works_at",
                    "object": "acme",
                    "co_occur": 3,
                    "last_seen": datetime(2026, 9, 1),
                    "provenance": "extracted",
                },
                {
                    "subject": "bob",
                    "relation": "likes",
                    "object": "tea",
                    "co_occur": 1,
                    "last_seen": datetime(2026, 9, 2),
                    "provenance": "",
                },
            ]

    ch = _CH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_list(
        FactsListInput(org="clickhouse", namespace="ns", include_sources=True)
    )
    assert [(r.subject, r.source_keys) for r in out.rows] == [("alice", ["k1", "k2"]), ("bob", [])]
    assert len(ch.query_all_calls) == 2
    sql, params = ch.query_all_calls[1]
    assert "FROM loom.entity_triple_memories FINAL" in sql
    assert "groupArray(10)(memory_key) AS source_keys" in sql
    assert "GROUP BY subject, relation, object" in sql and "PREWHERE" not in sql
    assert sorted(params["subjects"]) == ["alice", "bob"]
    assert sorted(params["relations"]) == ["likes", "works_at"]
    assert sorted(params["objects"]) == ["acme", "tea"]


def _edge(src: str, dst: str, w: int) -> dict[str, Any]:
    return {
        "src": src,
        "dst": dst,
        "relation": "",
        "direction": "",
        "pair_co_occur": w,
        "provenance": "",
    }


class _HopCH(StubCH):
    """Scripted per-frontier answers: `edges[entity]` lists (dst, weight)."""

    def __init__(self, edges: dict[str, list[tuple[str, int]]]) -> None:
        super().__init__()
        self.edges = edges

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.query_all_calls.append((sql, params or {}))
        if "FROM loom.entity_communities" in sql:
            return []
        p = params or {}
        out: list[dict[str, Any]] = []
        for src in p.get("frontier", []):
            cands = [(d, w) for d, w in self.edges.get(src, []) if d not in p.get("visited", [])]
            cands.sort(key=lambda x: (-x[1], x[0]))
            out.extend(_edge(src, d, w) for d, w in cands[: int(p.get("top_k_per_hop", 20))])
        return out


@pytest.mark.asyncio
async def test_traverse_trims_each_hop_before_expanding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hop 2 expands only the top-K hop-1 nodes, never every
    neighbour; one query per hop, the frontier of hop h+1 is exactly what
    hop h kept."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _HopCH(
        {
            "hub": [("a", 9), ("b", 8), ("c", 7), ("d", 1)],
            "a": [("a1", 5), ("hub", 9)],
            "b": [("b1", 4), ("a", 2)],
            "c": [("c1", 3)],
            "d": [("d1", 100)],
        }
    )
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="hub", max_hops=2, top_k_per_hop=3)
    )
    walks = [p for q, p in ch.query_all_calls if "frontier" in p]
    assert walks[0]["frontier"] == ["hub"] and walks[0]["visited"] == ["hub"]
    assert walks[1]["frontier"] == ["a", "b", "c"], "d was trimmed at hop 1 and never expands"
    assert set(walks[1]["visited"]) == {"hub", "a", "b", "c"}
    got = {n.entity: (n.hop, n.via_co_occur, n.path) for n in out.nodes}
    assert set(got) == {"a", "b", "c", "a1", "b1", "c1"}, "d1 (behind the trimmed d) is unreachable"
    assert got["a1"] == (2, 5, ["hub", "a", "a1"])
    # `a` reached at hop 1 is not reported again from `b` at hop 2.
    assert got["a"][0] == 1
    assert [n.hop for n in out.nodes] == sorted(n.hop for n in out.nodes)
    assert out.truncated is False


@pytest.mark.asyncio
async def test_traverse_max_nodes_caps_the_walk_and_flags_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _HopCH({"s": [(f"n{i}", 10 - i) for i in range(8)], "n0": [("deep", 1)]})
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o", namespace="n", seed_entity="s", max_hops=3, top_k_per_hop=20, max_nodes=5
        )
    )
    assert [n.entity for n in out.nodes] == ["n0", "n1", "n2", "n3", "n4"], (
        "strongest pairs survive the cap"
    )
    assert out.truncated is True
    assert len([p for q, p in ch.query_all_calls if "frontier" in p]) == 1, (
        "a capped hop ends the walk"
    )


@pytest.mark.asyncio
async def test_traverse_seed_falls_back_to_the_spelling_the_edges_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace can write "prs" into entity_edges while the taxonomy
    lists "pr": the first hop leaves from every spelling at once, and the seed
    is the spelling with edges."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _HopCH({"prs": [("review", 3)]})
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="pr", max_hops=1)
    )
    assert out.seed == "prs"
    assert [n.entity for n in out.nodes] == ["review"]
    frontiers = [p["frontier"] for q, p in ch.query_all_calls if "frontier" in p]
    assert frontiers == [["pr", "prs"]]


@pytest.mark.asyncio
async def test_traverse_unknown_seed_returns_no_nodes_after_the_variants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _HopCH({})
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="ghost", max_hops=3)
    )
    assert out.nodes == [] and out.seed == "ghost" and out.truncated is False
    assert len(ch.query_all_calls) == 1, "one hop from every spelling, no further hops"


@pytest.mark.asyncio
@pytest.mark.parametrize("seed_entity", ["repos", "repo"])
async def test_traverse_walks_from_every_spelling_that_has_edges(
    monkeypatch: pytest.MonkeyPatch, seed_entity: str
) -> None:
    """The noun lexicon keeps "repos" (a word it does not know), so one namespace can
    hold both "repo" and "repos". A walk from either reaches the neighbours of both in
    one first hop; no spelling of the seed is a node, and a path starts at the spelling
    its first edge is stored on."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _HopCH(
        {
            "repo": [("ci", 4), ("repos", 9)],
            "repos": [("fork", 2), ("ci", 1), ("repo", 9)],
            "fork": [("upstream", 5)],
        }
    )
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity=seed_entity, max_hops=2)
    )
    walks = [p for q, p in ch.query_all_calls if "frontier" in p]
    other = "repo" if seed_entity == "repos" else "repos"
    assert walks[0]["frontier"] == walks[0]["visited"] == [seed_entity, other]
    assert out.seed == seed_entity
    got = {n.entity: (n.hop, n.via_co_occur, n.path) for n in out.nodes}
    assert got == {
        "ci": (1, 4, ["repo", "ci"]),
        "fork": (1, 2, ["repos", "fork"]),
        "upstream": (2, 5, ["repos", "fork", "upstream"]),
    }
    assert len(walks) == 2, "one query per hop"


@pytest.mark.asyncio
async def test_traverse_names_no_edge_between_two_entities_that_share_a_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ "Mars" and "mar" each offer the other as a spelling and are two entities. A walk
    from "Mars" reaches the neighbours of both, each by the edge the graph holds."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _HopCH({"mars": [("planet", 3)], "mar": [("blemish", 2)], "blemish": [("skin", 1)]})
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="Mars", max_hops=2)
    )
    assert out.seed == "mars"
    assert {n.entity: n.path for n in out.nodes} == {
        "planet": ["mars", "planet"],
        "blemish": ["mar", "blemish"],
        "skin": ["mar", "blemish", "skin"],
    }


@pytest.mark.asyncio
async def test_traverse_from_a_name_reaches_the_node_an_older_rule_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace can hold "Tomas" as "toma", without its final "s"; a walk from "Tomas"
    leaves from that node, and names it as the seed it walked."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _HopCH({"toma": [("acme", 3)]})
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="Tomas", max_hops=1)
    )
    assert out.seed == "toma"
    assert [(n.entity, n.path) for n in out.nodes] == [("acme", ["toma", "acme"])]
    assert [p["frontier"] for q, p in ch.query_all_calls if "frontier" in p] == [["tomas", "toma"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("retired_status", ["superseded", "deleted"])
async def test_facts_list_source_status_flags_a_triple_with_no_active_row(
    monkeypatch: pytest.MonkeyPatch,
    retired_status: str,
) -> None:
    """The planes disagree when an open triple's every source row is
    superseded (a common multi-hop miss); `include_source_status` reads the
    rows' statuses in one more
    round-trip and flags the triple. A key with several rows reads live when
    any is; no known status is not evidence."""
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers

    class _CH(StubCH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            self.query_all_calls.append((sql, params or {}))
            if "FROM loom.entity_triple_memories" in sql:
                return [
                    {
                        "subject": "fatah",
                        "relation": "chairperson_of",
                        "object": "mahmoud abba",
                        "source_keys": ["fatah_chairperson_of"],
                    },
                    {
                        "subject": "fatah",
                        "relation": "chairperson_of",
                        "object": "moshe kahlon",
                        "source_keys": ["moshe_kahlon_chairperson", "fatah_chairperson"],
                    },
                ]
            if "FROM loom.memory_embeddings FINAL" in sql:
                assert sorted(params["keys"]) == [
                    "fatah_chairperson",
                    "fatah_chairperson_of",
                    "moshe_kahlon_chairperson",
                ]
                return [
                    {"memory_key": "fatah_chairperson_of", "statuses": [retired_status]},
                    {
                        "memory_key": "moshe_kahlon_chairperson",
                        "statuses": ["superseded", "active"],
                    },
                ]
            return [
                {
                    "subject": "fatah",
                    "relation": "chairperson_of",
                    "object": "mahmoud abba",
                    "co_occur": 2,
                    "last_seen": datetime(2026, 9, 14),
                    "provenance": "extracted",
                },
                {
                    "subject": "fatah",
                    "relation": "chairperson_of",
                    "object": "moshe kahlon",
                    "co_occur": 1,
                    "last_seen": datetime(2026, 9, 14),
                    "provenance": "extracted",
                },
                {
                    "subject": "fatah",
                    "relation": "found_in",
                    "object": "1959",
                    "co_occur": 1,
                    "last_seen": datetime(2026, 9, 14),
                    "provenance": "",
                },
            ]

    ch = _CH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_list(
        FactsListInput(org="clickhouse", namespace="ns", entity="fatah", include_source_status=True)
    )
    by_obj = {r.object: r for r in out.rows}
    assert by_obj["mahmoud abba"].stale is True
    assert [(s.memory_key, s.status) for s in by_obj["mahmoud abba"].sources] == [
        ("fatah_chairperson_of", retired_status)
    ]
    assert by_obj["moshe kahlon"].stale is False
    assert {s.status for s in by_obj["moshe kahlon"].sources} == {"active", ""}
    assert by_obj["1959"].stale is False and by_obj["1959"].sources == []
    # include_sources was not asked for: the keys stay off the wire, the statuses ride
    assert by_obj["mahmoud abba"].source_keys == []
    assert len(ch.query_all_calls) == 3
    assert facts_handlers.source_status(["superseded", "duplicate"]) == "superseded"
    assert (
        facts_handlers.triple_is_stale([]) is False
        and facts_handlers.triple_is_stale(["", ""]) is False
    )


@pytest.mark.asyncio
@pytest.mark.relink_cursor
async def test_a_relation_a_row_stands_behind_is_never_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a relation the support test served at a past time is marked stale
    # because the row that stated it was superseded since, or when a relation served on
    # its interval alone, one stored only as facet edges, is not marked.
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers
    from server.memory.domain.graph_relink import Cursor
    from server.workers import status_store

    async def cursor_rows(worker: str, **_: Any) -> list[str]:
        return [Cursor(0, "o", "p").text()]  # the first sweep is past namespace n

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)

    def listed(thing: str, *, facet_only: bool, source_keys: list[str]) -> dict[str, Any]:
        return {
            "subject": "alice",
            "relation": "own",
            "object": thing,
            "co_occur": 1,
            "last_seen": datetime(2026, 9, 14),
            "provenance_tier": "facet" if facet_only else "extracted",
            "facet_only": facet_only,
            "source_keys": source_keys,
            "ok": True,
            "short": False,
        }

    class _CH(StubCH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            self.query_all_calls.append((sql, params or {}))
            if "FROM loom.entity_triple_memories FINAL" in sql:
                return [
                    {
                        "subject": "alice",
                        "relation": "own",
                        "object": "tag",
                        "source_keys": ["k/gone"],
                    }
                ]
            if "FROM loom.memory_embeddings FINAL" in sql:
                return [
                    {"memory_key": "k/old", "statuses": ["superseded"]},
                    {"memory_key": "k/gone", "statuses": ["deleted"]},
                ]
            return [
                listed("car", facet_only=False, source_keys=["k/old"]),
                listed("tag", facet_only=True, source_keys=[]),
            ]

    monkeypatch.setattr(facts_handlers, "get_client", lambda: _CH())
    out = await facts_handlers.handle_facts_list(
        FactsListInput(
            org="o",
            namespace="n",
            subject="alice",
            as_of=datetime(2026, 9, 1),
            include_source_status=True,
        )
    )
    by_obj = {r.object: r for r in out.rows}
    assert [(s.memory_key, s.status) for s in by_obj["car"].sources] == [("k/old", "superseded")]
    assert by_obj["car"].stale is False
    assert [(s.memory_key, s.status) for s in by_obj["tag"].sources] == [("k/gone", "deleted")]
    assert by_obj["tag"].stale is True


class _HubHopCH(_HopCH):
    """_HopCH plus a scripted degree table: `degrees[entity]` answers the
    hub lookup (entities at or above the threshold)."""

    def __init__(self, edges: dict[str, list[tuple[str, int]]], degrees: dict[str, int]) -> None:
        super().__init__(edges)
        self.degrees = degrees

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        # The degree READ is the statement without the hop's join; a ranked
        # hop also names entity_degree but carries `frontier`.
        if "FROM loom.entity_degree" in sql and "frontier" not in (params or {}):
            self.query_all_calls.append((sql, params or {}))
            p = params or {}
            return [
                {"entity": e, "d": self.degrees.get(e, 0)}
                for e in p.get("ents", [])
                if e in self.degrees
            ]
        return await super().query_all(sql, params)


_HUB_GRAPH = {
    "alice": [("user", 50), ("acme", 9), ("bob", 4)],
    "user": [("weather", 40), ("lunch", 30), ("alice", 50)],
    "acme": [("q3_plan", 6), ("user", 20)],
    "bob": [("tea", 2)],
}
_HUB_DEGREES = {"user": 4_505, "alice": 60, "acme": 40, "bob": 8}


@pytest.mark.asyncio
async def test_traverse_hub_policy_reports_a_hub_but_does_not_expand_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`user` (degree 4,505) is reached at hop 1 and reported
    with `hub=True`, but its neighbourhood (weather, lunch) never enters the
    walk; the other hop-1 nodes expand as before. One degree read per hop,
    over that hop's new nodes only."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _HubHopCH(_HUB_GRAPH, _HUB_DEGREES)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o",
            namespace="n",
            seed_entity="alice",
            max_hops=2,
            top_k_per_hop=5,
            hub_degree=500,
        )
    )
    by_name = {n.entity: n for n in out.nodes}
    assert set(by_name) == {"user", "acme", "bob", "q3_plan", "tea"}
    assert by_name["user"].hub is True and by_name["user"].hop == 1
    assert all(not n.hub for n in out.nodes if n.entity != "user")
    assert out.hubs == ["user"]
    assert out.truncated is False, "a held hub is a choice, not a truncation"
    walks = [p for q, p in ch.query_all_calls if "frontier" in p]
    assert walks[1]["frontier"] == ["acme", "bob"], "the hub left the frontier"
    degree_reads = [
        (q, p) for q, p in ch.query_all_calls if "FROM loom.entity_degree" in q and "ents" in p
    ]
    assert len(degree_reads) == 2, "one read per hop"
    assert sorted(degree_reads[0][1]["ents"]) == ["acme", "bob", "user"]
    assert degree_reads[0][1]["ns"] == "n" and "hub" not in degree_reads[0][1], (
        "the rule is applied in Python, the read returns every degree"
    )
    assert "sum(degree) AS d" in degree_reads[0][0] and "HAVING" not in degree_reads[0][0]
    assert by_name["user"].degree == 4_505 and by_name["acme"].degree == 40, (
        "every reached node carries the degree the policy read"
    )


@pytest.mark.asyncio
async def test_traverse_hub_policy_never_holds_the_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seeding from the hub itself is how a caller asks for its neighbourhood:
    the seed's degree is never consulted and the walk expands it."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _HubHopCH(_HUB_GRAPH, _HUB_DEGREES)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o", namespace="n", seed_entity="user", max_hops=1, top_k_per_hop=5, hub_degree=500
        )
    )
    assert {n.entity for n in out.nodes} == {"weather", "lunch", "alice"}
    assert out.hubs == []
    degree_reads = [p for q, p in ch.query_all_calls if "ents" in p]
    assert degree_reads and "user" not in degree_reads[0]["ents"]


@pytest.mark.asyncio
async def test_traverse_hub_policy_is_off_by_default_and_reads_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off: the walk is byte-for-byte the plain one — no
    degree read, the hub expands, `hubs` is empty. The request's
    `hub_degree` turns the absolute rule on."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers
    from server.settings import settings

    monkeypatch.setattr(settings, "facts_traverse_hub_share", 0.0, raising=False)
    ch = _HubHopCH(_HUB_GRAPH, _HUB_DEGREES)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="alice", max_hops=2, top_k_per_hop=5)
    )
    assert "weather" in {n.entity for n in out.nodes}, "off = the hub expands"
    assert out.hubs == [] and all(not n.hub for n in out.nodes)
    assert not [q for q, p in ch.query_all_calls if "ents" in p and "entity_degree" in q]

    facts_handlers.reset_traverse_cache()
    ch2 = _HubHopCH(_HUB_GRAPH, _HUB_DEGREES)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch2)
    out2 = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o", namespace="n", seed_entity="alice", max_hops=2, top_k_per_hop=5, hub_degree=500
        )
    )
    assert out2.hubs == ["user"] and "weather" not in {n.entity for n in out2.nodes}


@pytest.mark.asyncio
async def test_traverse_hub_lookup_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """A namespace whose degree table cannot be read walks as if the policy
    were off; the graph step never blocks an answer."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers
    from server.observability import degradations

    degradations.begin()

    class _Broken(_HopCH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            if "FROM loom.entity_degree" in sql and "frontier" not in (params or {}):
                raise RuntimeError("Table loom.entity_degree does not exist")
            return await super().query_all(sql, params)

    ch = _Broken(_HUB_GRAPH)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o",
            namespace="n",
            seed_entity="alice",
            max_hops=2,
            top_k_per_hop=5,
            hub_degree=500,
        )
    )
    assert "weather" in {n.entity for n in out.nodes} and out.hubs == []
    # The walk says the policy was off, and the memo does not keep it for the next caller.
    assert degradations.current() == ["facts.traverse: hub_policy_off (RuntimeError)"]
    assert len(facts_handlers._walks) == 0


def test_is_hub_rules_compose_and_ignore_unknown_degrees() -> None:
    """A node is a hub by the absolute rule (degree >=
    hub_degree) or the relative one (via_co_occur / degree <= hub_share);
    a node the degree table does not know is never a hub; 0 turns a rule off."""
    from server.memory.app.facts import is_hub

    # clickhouse -> bug on a large graph: 191 of 56,321 (0.34%).
    assert is_hub(191, 56_321, hub_degree=0, hub_share=0.01) is True
    # alice -> acme: 9 of 40 (22%) — a strong, specific pair, even though
    # acme's degree is above a low absolute threshold.
    assert is_hub(9, 40, hub_degree=0, hub_share=0.01) is False
    assert is_hub(9, 40, hub_degree=30, hub_share=0.0) is True, (
        "the absolute rule alone still holds it"
    )
    assert is_hub(9, 40, hub_degree=0, hub_share=0.0) is False, "both off = expand"
    assert is_hub(1, 0, hub_degree=1, hub_share=0.5) is False, "unknown degree is never a hub"
    assert is_hub(2, 100, hub_degree=0, hub_share=0.02) is True, "at the share counts as held"


@pytest.mark.asyncio
async def test_traverse_hub_share_holds_the_node_the_edge_barely_explains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the unit graph: alice -> user is 50 of 4,505 (1.1%),
    alice -> acme 9 of 40 (22%), alice -> bob 4 of 8 (50%). At hub_share 0.02
    only `user` is held; the absolute rule at 500 would have held the same
    node here, but on a graph where every strong pair is a hub the share
    rule keeps expanding the specific ones."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _HubHopCH(_HUB_GRAPH, _HUB_DEGREES)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o",
            namespace="n",
            seed_entity="alice",
            max_hops=2,
            top_k_per_hop=5,
            hub_degree=0,
            hub_share=0.02,
        )
    )
    by_name = {n.entity: n for n in out.nodes}
    assert out.hubs == ["user"] and by_name["user"].hub is True
    assert {n.entity for n in out.nodes} == {"user", "acme", "bob", "q3_plan", "tea"}
    walks = [p for q, p in ch.query_all_calls if "frontier" in p]
    assert walks[1]["frontier"] == ["acme", "bob"]
    # A looser share holds acme too (9 / 40 = 0.225 <= 0.25) and bob expands alone.
    facts_handlers.reset_traverse_cache()
    ch2 = _HubHopCH(_HUB_GRAPH, _HUB_DEGREES)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch2)
    out2 = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o",
            namespace="n",
            seed_entity="alice",
            max_hops=2,
            top_k_per_hop=5,
            hub_degree=0,
            hub_share=0.25,
        )
    )
    assert out2.hubs == ["user", "acme"]
    assert {n.entity for n in out2.nodes} == {"user", "acme", "bob", "tea"}


@pytest.mark.asyncio
async def test_traverse_hub_share_reads_the_setting_and_a_zero_request_turns_it_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers
    from server.settings import settings

    monkeypatch.setattr(settings, "facts_traverse_hub_share", 0.02, raising=False)
    ch = _HubHopCH(_HUB_GRAPH, _HUB_DEGREES)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="alice", max_hops=2, top_k_per_hop=5)
    )
    assert out.hubs == ["user"], "the deployment default applies when the request is silent"

    facts_handlers.reset_traverse_cache()
    ch2 = _HubHopCH(_HUB_GRAPH, _HUB_DEGREES)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch2)
    out2 = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o", namespace="n", seed_entity="alice", max_hops=2, top_k_per_hop=5, hub_share=0
        )
    )
    assert out2.hubs == [] and "weather" in {n.entity for n in out2.nodes}
    assert not [q for q, p in ch2.query_all_calls if "ents" in p and "entity_degree" in q], (
        "both rules off = no degree read at all"
    )


def test_hop_sql_rank_by_co_occur_is_the_plain_statement_and_specificity_joins_degrees() -> None:
    """`co_occur` leaves the hop statement as it was (no join,
    ordered by co-mentions); `specificity` / `cosine` join entity_degree on
    the neighbour, order by the ratio with co-mentions as the tie-break, and
    return `degree` so the hub policy needs no second read."""
    from server.memory.store.fact_graph import _traverse_hop_sql

    plain = {"relation_predicate": "", "validity_predicate": ""}
    base = _traverse_hop_sql(typed=False, **plain)
    same = _traverse_hop_sql(typed=False, **plain, rank_by="co_occur")
    assert base == same and "JOIN" not in base and "ORDER BY src, pair_co_occur DESC, dst" in base
    spec = _traverse_hop_sql(typed=False, **plain, rank_by="specificity")
    assert "LEFT JOIN" in spec and "FROM loom.entity_degree" in spec
    assert "toFloat64(p.pair_co_occur) / greatest(degree, pair_co_occur) AS rank_score" in spec
    assert "ORDER BY src, rank_score DESC, pair_co_occur DESC, dst" in spec
    assert spec.strip().startswith(
        "SELECT src, dst, relation, direction, pair_co_occur, provenance, valid_from, valid_to,"
        " degree"
    )
    assert "LIMIT {top_k_per_hop:UInt32} BY src" in spec
    cos = _traverse_hop_sql(typed=True, **plain, rank_by="cosine")
    assert "/ sqrt(greatest(degree, pair_co_occur)) AS rank_score" in cos
    assert "FROM loom.entity_triples" in cos, "the typed edge set gets the same join"


class _RankedHopCH(_HubHopCH):
    """Plays the specificity-ranked hop: the same edges, ordered by
    pair / degree within each parent, carrying `degree` on every row."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        if "FROM loom.entity_degree" in sql and "frontier" not in (params or {}):
            return await super().query_all(sql, params)
        self.query_all_calls.append((sql, params or {}))
        p = params or {}
        out: list[dict[str, Any]] = []
        for src in p.get("frontier", []):
            cands = [(d, w) for d, w in self.edges.get(src, []) if d not in p.get("visited", [])]
            if "rank_score" in sql:
                cands.sort(
                    key=lambda x: (-(x[1] / max(self.degrees.get(x[0], 0), x[1])), -x[1], x[0])
                )
            else:
                cands.sort(key=lambda x: (-x[1], x[0]))
            for d, w in cands[: int(p.get("top_k_per_hop", 20))]:
                row = _edge(src, d, w)
                if "rank_score" in sql:
                    row["degree"] = self.degrees.get(d, 0)
                out.append(row)
        return out


@pytest.mark.asyncio
async def test_traverse_rank_by_specificity_keeps_the_pairs_the_parent_explains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the unit graph, alice's pairs by co-mentions are user 50 > acme 9 >
    bob 4; by specificity they are bob 4/8 > acme 9/40 > user 50/4,505. With
    K=2, `co_occur` keeps user and acme, `specificity` keeps bob and acme —
    and the hub policy reads no degrees of its own because the hop carried
    them."""
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    ch = _RankedHopCH(_HUB_GRAPH, _HUB_DEGREES)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    raw = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o",
            namespace="n",
            seed_entity="alice",
            max_hops=1,
            top_k_per_hop=2,
            hub_share=0.01,
            rank_by="co_occur",
        )
    )
    assert {n.entity for n in raw.nodes} == {"user", "acme"}
    facts_handlers.reset_traverse_cache()
    ch2 = _RankedHopCH(_HUB_GRAPH, _HUB_DEGREES)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch2)
    spec = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o",
            namespace="n",
            seed_entity="alice",
            max_hops=1,
            top_k_per_hop=2,
            hub_share=0.01,
            rank_by="specificity",
        )
    )
    assert {n.entity for n in spec.nodes} == {"bob", "acme"}
    assert {n.entity: n.degree for n in spec.nodes} == {"bob": 8, "acme": 40}, (
        "degree comes from the hop's join"
    )
    assert not [q for q, p in ch2.query_all_calls if "ents" in p and "entity_degree" in q], (
        "no separate degree read when the hop carried the degrees"
    )
    assert spec.hubs == [] and all(not n.hub for n in spec.nodes)


@pytest.mark.asyncio
async def test_traverse_rank_by_reads_the_setting_and_the_request_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import ValidationError

    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers
    from server.settings import settings

    with pytest.raises(ValidationError):
        FactsTraverseInput(org="o", namespace="n", seed_entity="alice", rank_by="pagerank")
    monkeypatch.setattr(settings, "facts_traverse_rank_by", "specificity", raising=False)
    assert (
        facts_handlers._rank_by_for(FactsTraverseInput(org="o", namespace="n", seed_entity="a"))
        == "specificity"
    )
    assert (
        facts_handlers._rank_by_for(
            FactsTraverseInput(org="o", namespace="n", seed_entity="a", rank_by="cosine")
        )
        == "cosine"
    )


@pytest.mark.asyncio
async def test_facts_list_and_related_match_the_canonical_and_the_lowered_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A facet row holds the canonical node, or (stored earlier) the name lowered.
    from server.memory.api.models_facts import FactsListInput, FactsRelatedInput
    from server.memory.app import facts as facts_handlers
    from server.memory.domain.graph_quality import facet_triples

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    name = "error:HTTPError(404)"
    [(_, _, node)] = facet_triples("bot", [], [], [name], [])
    both = [node, name.lower()]

    await facts_handlers.handle_facts_list(FactsListInput(org="o", namespace="n", object=name))
    await facts_handlers.handle_facts_list(FactsListInput(org="o", namespace="n", entity=name))
    out = await facts_handlers.handle_facts_related(
        FactsRelatedInput(org="o", namespace="n", entity=name)
    )
    assert [p.get("obj") or p.get("ent") for _, p in ch.query_all_calls] == [both, both, both]
    assert out.entity == node
    await facts_handlers.handle_facts_list(
        FactsListInput(org="o", namespace="n", subject="Alice's")
    )
    # Then the plural a writer keeps for a word the noun lexicon does not know.
    assert ch.query_all_calls[-1][1]["subj"] == ["alice", "alice's", "alices"]


class _TriplesCH(StubCH):
    """`entity_triples` rows, filtered by the subject/object/entity IN lists the
    statement names, as ClickHouse would."""

    def __init__(self, triples: list[tuple[str, str, str]]) -> None:
        super().__init__()
        self.triples = triples

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.query_all_calls.append((sql, params or {}))
        p = params or {}
        if "neighbor" in sql:  # facts.related: one row a neighbour, its sides summed
            ent = p["ent"]
            ends = [(o, "object") for s, _, o in self.triples if s in ent]
            ends += [(s, "subject") for s, _, o in self.triples if o in ent]
            sides: dict[str, list[str]] = {}
            for n, side in ends:
                sides.setdefault(n, []).append(side)
            return [
                {"neighbor": n, "role": of[0] if len(set(of)) == 1 else "both", "co_occur": len(of)}
                for n, of in sides.items()
            ]
        rows = []
        for s, r, o in self.triples:
            if "subj" in p and s not in p["subj"] or "obj" in p and o not in p["obj"]:
                continue
            if "ent" in p and s not in p["ent"] and o not in p["ent"]:
                continue
            last = datetime(2026, 1, 1, tzinfo=UTC)
            rows.append(
                {"subject": s, "relation": r, "object": o, "co_occur": 1, "last_seen": last}
            )
        return rows


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "stored"),
    [
        ("repos", "repo"),  # the lexicon keeps "repos": another write said "repo"
        ("Repo", "repos"),
        ("Tomas", "toma"),  # a row can hold the name without its final "s"
    ],
)
async def test_facts_list_finds_a_name_stored_in_another_spelling(
    monkeypatch: pytest.MonkeyPatch, name: str, stored: str
) -> None:
    from server.memory.api.models_facts import FactsListInput, FactsRelatedInput
    from server.memory.app import facts as facts_handlers

    ch = _TriplesCH([(stored, "use", "ci"), ("ci", "build", stored), ("x", "use", "y")])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    by = {}
    for field in ("subject", "object", "entity"):
        out = await facts_handlers.handle_facts_list(
            FactsListInput(org="o", namespace="n", **{field: name})
        )
        by[field] = [(r.subject, r.object) for r in out.rows]
    # The row shows the spelling it was stored in.
    assert by == {
        "subject": [(stored, "ci")],
        "object": [("ci", stored)],
        "entity": [(stored, "ci"), ("ci", stored)],
    }
    related = await facts_handlers.handle_facts_related(
        FactsRelatedInput(org="o", namespace="n", entity=name)
    )
    lists = [p.get("subj") or p.get("obj") or p.get("ent") for _, p in ch.query_all_calls]
    assert all(stored in spellings for spellings in lists)
    assert len(ch.query_all_calls) == 4, "one statement per call"
    assert related.entity == lists[0][0]
    assert [(n.entity, n.role) for n in related.related] == [("ci", "both")]


@pytest.mark.asyncio
async def test_a_name_with_no_canonical_form_matches_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsListInput, FactsRelatedInput
    from server.memory.app import facts as facts_handlers

    ch = StubCH()
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    for blank in (" ", "``"):
        out = await facts_handlers.handle_facts_related(
            FactsRelatedInput(org="o", namespace="n", entity=blank)
        )
        assert out.entity == "" and out.related == []
        for field in ("entity", "subject", "object"):
            listed = await facts_handlers.handle_facts_list(
                FactsListInput(org="o", namespace="n", **{field: blank})
            )
            assert listed.rows == [], field
    assert ch.query_all_calls == []  # nothing to match, so nothing is asked


def _graph_reads(ch: StubCH) -> list[str]:
    """The statements a walk or a path sent for a frontier."""
    return [sql for sql, params in ch.query_all_calls if "frontier" in params]


@pytest.mark.asyncio
async def test_a_typed_path_never_reads_the_relink_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a path with `labeled` or `relations` reads the relink worker's cursor
    # before it knows it reads triples: a cursor that cannot be read would fail a read
    # the support test does not apply to.
    from server.memory.api.models_facts import FactsPathInput
    from server.memory.app import facts as facts_handlers
    from server.memory.app import graph_support

    async def read(org: str, namespace: str) -> bool:
        raise AssertionError("the switch was read")

    monkeypatch.setattr(graph_support, "applies", read)
    scope = {"org": "o", "namespace": "n"}
    typed: tuple[dict[str, Any], ...] = ({"labeled": True}, {"relations": ["works_at"]})
    for how in typed:
        ch = StubCH()
        monkeypatch.setattr(facts_handlers, "get_client", lambda ch=ch: ch)
        await facts_handlers.handle_facts_path(
            FactsPathInput(**scope, entity_a="alice", entity_b="bob", **how)
        )
        reads = _graph_reads(ch)
        assert reads
        assert all("loom.entity_triples" in sql for sql in reads)
        assert not any("entity_triple_rows" in sql or "entity_edge_rows" in sql for sql in reads)


@pytest.mark.asyncio
@pytest.mark.relink_cursor
async def test_the_relation_reads_test_support_once_the_sweep_has_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when `facts.list`, `facts.related` or a walk with `labeled` or `relations`
    # sends no support test in a namespace a sweep that keys links has gone past, sends
    # one in a namespace the sweep has not reached, or tests relations by pair links.
    from server.memory.api.models_facts import (
        FactsListInput,
        FactsRelatedInput,
        FactsTraverseInput,
    )
    from server.memory.app import facts as facts_handlers
    from server.memory.domain.graph_relink import Cursor
    from server.workers import status_store

    async def cursor_rows(worker: str, **_: Any) -> list[str]:
        return [Cursor(0, "o", "p").text()]  # the first sweep is in namespace p

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)

    async def relation_reads(namespace: str) -> list[str]:
        ch = StubCH()
        monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
        scope = {"org": "o", "namespace": namespace}
        await facts_handlers.handle_facts_list(FactsListInput(**scope))
        await facts_handlers.handle_facts_list(FactsListInput(**scope, subject="alice"))
        await facts_handlers.handle_facts_related(FactsRelatedInput(**scope, entity="alice"))
        for how in ({"labeled": True}, {"relations": ["works_at"]}):
            facts_handlers.reset_traverse_cache()
            await facts_handlers.handle_facts_traverse(
                FactsTraverseInput(**scope, seed_entity="alice", **how)
            )
        reads = [sql for sql, _ in ch.query_all_calls if "loom.entity_triples" in sql]
        assert len(reads) >= 5
        return reads

    swept = await relation_reads("n")
    assert all("FROM loom.entity_triple_rows" in sql for sql in swept)
    assert all("loom.entity_edge_rows" not in sql for sql in swept)
    assert not any("entity_triple_rows" in sql for sql in await relation_reads("q"))


@pytest.mark.asyncio
@pytest.mark.relink_cursor
async def test_a_walk_and_a_path_over_pairs_test_support_once_the_sweep_has_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a walk or a path over pairs sends no support test in a namespace the
    # relink worker's cursor says a sweep that keys links has gone past, or sends one
    # in a namespace the sweep has not reached.
    from server.memory.api.models_facts import FactsPathInput, FactsTraverseInput
    from server.memory.app import facts as facts_handlers
    from server.memory.domain.graph_relink import WORKER, Cursor
    from server.workers import status_store

    cursor_reads: list[str] = []

    async def cursor_rows(worker: str, **_: Any) -> list[str]:
        cursor_reads.append(worker)
        return [Cursor(0, "o", "p").text()]  # the first sweep is in namespace p

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)

    async def graph_reads(namespace: str) -> list[str]:
        ch = StubCH()
        monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
        scope = {"org": "o", "namespace": namespace}
        await facts_handlers.handle_facts_traverse(FactsTraverseInput(**scope, seed_entity="alice"))
        walked = len(_graph_reads(ch))
        await facts_handlers.handle_facts_path(
            FactsPathInput(**scope, entity_a="alice", entity_b="bob")
        )
        reads = _graph_reads(ch)
        assert 0 < walked < len(reads)
        return reads

    assert all("loom.entity_edge_rows" in sql for sql in await graph_reads("n"))
    assert not any("loom.entity_edge_rows" in sql for sql in await graph_reads("q"))
    assert cursor_reads and set(cursor_reads) == {WORKER}


@pytest.mark.asyncio
async def test_a_short_read_is_made_again_with_every_pair_tested_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a windowed hop or frontier that says a parent may have supported pairs
    # past its window is served as read, when one that says nothing is read twice, or
    # when the second read is not counted.
    from server.memory.app import facts as facts_handlers
    from server.observability import metrics

    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_graph_support_reread", lambda *, op: counted.append(op))

    class Reads(StubCH):
        def __init__(self, windowed: list[dict[str, Any]]) -> None:
            super().__init__()
            self.answers = {"windowed": windowed, "whole": [{"src": "a", "dst": "c"}]}

        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            await super().query_all(sql, params)
            return self.answers[sql]

    kept = [{"src": "a", "dst": "b", "short": 0}]
    ch = Reads(kept)
    rows = await facts_handlers._supported_rows(ch, "facts.traverse", "windowed", "whole", {"k": 1})
    assert (rows, counted) == (kept, [])
    assert ch.query_all_calls == [("windowed", {"k": 1})]

    ch = Reads([*kept, {"src": "d", "dst": "e", "short": 1}])
    rows = await facts_handlers._supported_rows(ch, "facts.path", "windowed", "whole", {"k": 1})
    assert (rows, counted) == ([{"src": "a", "dst": "c"}], ["facts.path"])
    assert ch.query_all_calls == [("windowed", {"k": 1}), ("whole", {"k": 1})]


@pytest.mark.asyncio
async def test_the_neighbours_are_read_from_a_window_and_again_when_it_is_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when `facts.related` under the support test sends the read that tests every
    # relation of the entity first, serves a short window as its answer, does not count
    # the second read, sends either read where the test does not apply, asks a
    # statement for more rows than the neighbours wanted, or merges or ranks again the
    # rows a statement answered.
    from server.memory.api.models_facts import FactsRelatedInput
    from server.memory.app import facts as facts_handlers
    from server.memory.store import fact_relations
    from server.observability import metrics

    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_graph_support_reread", lambda *, op: counted.append(op))
    windowed, whole = fact_relations.related_statements(past=False)
    plain = fact_relations.related_sql()

    class Reads(StubCH):
        def __init__(self, answers: dict[str, list[dict[str, Any]]]) -> None:
            super().__init__()
            self.answers = answers

        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            await super().query_all(sql, params)
            return self.answers.get(sql, [])

    async def related(
        supported: bool, answers: dict[str, list[dict[str, Any]]]
    ) -> tuple[list[tuple[str, int, str]], list[str]]:
        async def needs(org: str, namespace: str) -> bool:
            return supported

        ch = Reads(answers)
        monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
        monkeypatch.setattr(facts_handlers, "_needs_support", needs)
        out = await facts_handlers.handle_facts_related(
            FactsRelatedInput(org="o", namespace="n", entity="alice", top_k=3)
        )
        sent = [sql for sql, _ in ch.query_all_calls]
        # Each statement sums a neighbour's two sides before its cut, so the cut is the
        # neighbours asked for.
        assert [params["lim"] for _, params in ch.query_all_calls] == [3] * len(sent)
        return [(r.entity, r.co_occur, r.role) for r in out.related], sent

    def row(neighbor: str, co_occur: int, role: str = "object", **more: int) -> dict[str, Any]:
        return {"neighbor": neighbor, "role": role, "co_occur": co_occur, **more}

    kept = {windowed: [row("bob", 3, short=0)], whole: [row("cara", 2)]}
    assert await related(True, kept) == ([("bob", 3, "object")], [windowed])
    assert counted == []
    # A short window returns its first neighbour, supported or not, to carry the mark:
    # with no relation that passes it has no `role`, and is never the answer.
    short = {windowed: [row("bob", 0, "", short=1)], whole: [row("cara", 2, "subject")]}
    assert await related(True, short) == ([("cara", 2, "subject")], [windowed, whole])
    assert counted == ["facts.related"]
    assert await related(False, {plain: [row("dan", 1)]}) == ([("dan", 1, "object")], [plain])
    # `alice own bob` 3, `alice like ann` 2, `ann know alice` 1: the statement answers
    # ann once, on both sides, before bob. The rows are served as they arrive: reversed,
    # they stay reversed.
    tied = [row("ann", 3, "both", short=0), row("bob", 3, short=0)]
    served = [("ann", 3, "both"), ("bob", 3, "object")]
    assert await related(True, {windowed: tied}) == (served, [windowed])
    assert await related(True, {windowed: tied[::-1]}) == (served[::-1], [windowed])
