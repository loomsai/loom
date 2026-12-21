"""facts.path — a path between two entities.

Pure search mechanics in memory/domain/graph_path plus the handler driving a
stubbed ClickHouse one frontier at a time.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.domain import graph_path as gp
from tests.unit.ch_fake import identity_answers_nothing


@pytest.fixture(autouse=True)
def _no_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    identity_answers_nothing(monkeypatch)


def _row(src: str, dst: str, co: int = 1, rel: str = "", direction: str = "", degree: int = 1):
    return {
        "src": src,
        "dst": dst,
        "relation": rel,
        "direction": direction,
        "pair_co_occur": co,
        "valid_from": None,
        "valid_to": None,
        "degree": degree,
    }


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------


def test_absorb_keeps_first_parent_and_advances_frontier() -> None:
    a = gp.Side(root="alice")
    new = gp.absorb(a, [_row("alice", "acme", 3), _row("alice", "bob", 1), _row("zed", "x")])
    assert new == ["acme", "bob"]  # "zed" is not on this side's frontier: ignored
    assert a.depth == 1 and a.frontier == ["acme", "bob"]
    # A later row for an already-reached entity does not overwrite the parent.
    gp.absorb(a, [_row("acme", "bob", 9), _row("acme", "retry storm")])
    assert a.parents["bob"][0] == "alice"
    assert a.depth_of("retry storm") == 2


def test_meet_picks_fewest_total_hops_and_orients_edges_a_to_b() -> None:
    a = gp.Side(root="alice")
    gp.absorb(a, [_row("alice", "acme", 3), _row("alice", "team", 1)])
    b = gp.Side(root="retry storm")
    gp.absorb(b, [_row("retry storm", "acme", 2, "caused", "out"), _row("retry storm", "pager")])
    hit = gp.meet(a, b, ["acme", "pager"])
    assert hit is not None
    nodes, edges = hit
    assert nodes == ["alice", "acme", "retry storm"]
    assert [(e.entity_a, e.entity_b) for e in edges] == [("alice", "acme"), ("acme", "retry storm")]
    # The b-side edge was fetched as retry storm -> acme ("out"); on the path
    # it reads acme -> retry storm, so its direction flips.
    assert edges[1].relation == "caused" and edges[1].direction == "in"
    assert edges[0].co_occur == 3 and edges[1].co_occur == 2


def test_meet_prefers_shorter_when_two_candidates() -> None:
    a = gp.Side(root="a")
    gp.absorb(a, [_row("a", "m1"), _row("a", "x")])
    gp.absorb(a, [_row("x", "m2")])
    b = gp.Side(root="b")
    gp.absorb(b, [_row("b", "m1"), _row("b", "m2")])
    nodes, _ = gp.meet(a, b, ["m2", "m1"])  # m1: 1+1, m2: 2+1
    assert nodes == ["a", "m1", "b"]
    assert gp.meet(a, b, ["nowhere"]) is None


def test_pick_side_expands_the_smaller_frontier() -> None:
    a = gp.Side(root="a", frontier=["a1", "a2", "a3"])
    b = gp.Side(root="b", frontier=["b1"])
    assert gp.pick_side(a, b) is b
    b.frontier = ["b1", "b2", "b3"]
    assert gp.pick_side(a, b) is a  # full tie goes to a
    a.depth = 1
    assert gp.pick_side(a, b) is b  # equal frontiers: the shallower side, so they alternate


# ---------------------------------------------------------------------------
# handler
# ---------------------------------------------------------------------------


class StubCH:
    def __init__(self, frontiers: list[list[dict[str, Any]]]) -> None:
        self.frontiers = list(frontiers)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.calls.append((sql, params or {}))
        return self.frontiers.pop(0) if self.frontiers else []


def _input(**kw: Any):
    from server.memory.api.models_facts import FactsPathInput

    # Each side starts from every spelling of its name ("alice", "alices"; "retry storm",
    # "retry storms") and the smaller frontier expands first, so the two ends have as
    # many spellings: the scripted frontiers below answer a, then b.
    base = {
        "org": "clickhouse",
        "namespace": "ns",
        "entity_a": "Alice",
        "entity_b": "Retry Storms",
    }
    base.update(kw)
    return FactsPathInput(**base)


@pytest.mark.asyncio
async def test_path_found_meeting_in_the_middle(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import facts as facts_handlers

    ch = StubCH(
        [
            [_row("alice", "acme", 4), _row("alice", "bob", 1)],  # expand a (tie → a)
            [_row("retry storm", "acme", 2)],  # b's frontier is smaller now (1 < 2)
        ]
    )
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input())
    assert out.found is True
    assert out.entity_a == "alice" and out.entity_b == "retry storm"  # canonicalised
    assert out.path == ["alice", "acme", "retry storm"]
    assert out.hops == 2 and len(out.edges) == 2 and out.truncated is False
    assert [e.co_occur for e in out.edges] == [4, 2]
    # Each frontier query names the side being expanded and shares traverse's
    # default validity and aggregation.
    (sql0, p0), (sql1, p1) = ch.calls
    assert p0["frontier"] == ["alice", "alices"]
    assert p1["frontier"] == ["retry storm", "retry storms"]
    assert "(valid_to IS NULL OR valid_to > now())" in sql0 and "as_of" not in p0
    assert "toUInt32(sum(co_occur)) AS pair_co_occur" in sql0
    assert "HAVING pair_co_occur >= {min_co:UInt32}" in sql0
    assert "loom.entity_edges" in sql0 and "loom.entity_triples" not in sql0


@pytest.mark.asyncio
async def test_same_entity_is_a_zero_hop_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import facts as facts_handlers

    ch = StubCH([])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input(entity_a="The User", entity_b="user"))
    assert out.found and out.path == ["user"] and out.hops == 0 and out.edges == []
    assert ch.calls == []


@pytest.mark.asyncio
async def test_not_connected_is_not_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import facts as facts_handlers

    # a has one neighbour, b has none: b's frontier empties, the loop stops
    # before the budget, and nothing was trimmed → a definite "no".
    ch = StubCH([[_row("alice", "acme")], []])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input(max_hops=4))
    assert out.found is False and out.path == [] and out.truncated is False
    assert out.hops == 2


@pytest.mark.asyncio
async def test_budget_exhausted_with_live_frontiers_is_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import facts as facts_handlers

    ch = StubCH([[_row("alice", "acme"), _row("alice", "bob")], [_row("retry storm", "pager")]])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input(max_hops=2))
    assert out.found is False and out.truncated is True and out.hops == 2
    assert len(ch.calls) == 2  # never a third query past the budget


@pytest.mark.asyncio
async def test_per_hop_trim_marks_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import facts as facts_handlers

    ch = StubCH([[_row("alice", "acme", degree=50)], []])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input(top_k_per_hop=1, max_hops=3))
    assert out.found is False and out.truncated is True


@pytest.mark.asyncio
async def test_as_of_and_typed_relations_mirror_traverse(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import facts as facts_handlers

    ch = StubCH(
        [
            [_row("alice", "acme", 1, "work_at", "out"), _row("alice", "bob", 1, "know", "out")],
            [_row("retry storm", "acme", 1, "caus", "out")],
        ]
    )
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    as_of = datetime(2024, 6, 1, tzinfo=UTC)
    out = await facts_handlers.handle_facts_path(
        _input(as_of=as_of, relations=["works at", "Causes"])
    )
    sql, params = ch.calls[0]
    assert "loom.entity_triples" in sql and "loom.entity_edges" not in sql
    assert "valid_from IS NULL OR valid_from <= {as_of:DateTime}" in sql
    assert "valid_to IS NULL OR valid_to > {as_of:DateTime}" in sql
    assert params["as_of"] == as_of
    assert params["rels"] == ["work_at", "caus"]  # normalised like the write path
    assert out.found
    assert [(e.relation, e.direction) for e in out.edges] == [("work_at", "out"), ("caus", "in")]


@pytest.mark.asyncio
@pytest.mark.parametrize("labeled", [False, True])
async def test_a_blank_relation_is_no_relation_to_the_path(
    monkeypatch: pytest.MonkeyPatch, labeled: bool
) -> None:
    # Fails when a blank entry of `relations` makes the path typed with no relation to
    # match (`relation IN []`), so the path is never found.
    from server.memory.app import facts as facts_handlers

    sent = []
    for relations in ([], [" ", ""]):
        ch = StubCH([])
        monkeypatch.setattr(facts_handlers, "get_client", lambda ch=ch: ch)
        await facts_handlers.handle_facts_path(_input(labeled=labeled, relations=relations))
        sent.append(ch.calls[0])
    assert sent[0] == sent[1]


@pytest.mark.asyncio
async def test_a_path_leaves_from_the_spelling_its_end_is_stored_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The lexicon keeps "repos" (a word it does not know): the edges can hold "repo".
    from server.memory.app import facts as facts_handlers

    ch = StubCH([[_row("repo", "webhook", 3)]])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input(entity_a="repos", entity_b="Webhook"))
    assert out.found and out.entity_a == "repos" and out.entity_b == "webhook"
    assert out.path == ["repo", "webhook"] and out.hops == 1
    edges = [(e.entity_a, e.entity_b, e.co_occur) for e in out.edges]
    assert edges == [("repo", "webhook", 3)]
    assert [p["frontier"] for _, p in ch.calls] == [["repos", "repo"]]


@pytest.mark.asyncio
async def test_a_path_reaches_the_node_an_older_rule_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Before the noun lexicon "Tomas" was stored as "toma"; the other end, with one
    # spelling, expands first and meets that node.
    from server.memory.app import facts as facts_handlers

    ch = StubCH([[_row("acme", "toma", 2)]])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input(entity_a="Tomas", entity_b="Acme"))
    assert out.found and out.entity_a == "tomas"
    assert out.path == ["toma", "acme"]
    assert [(e.entity_a, e.entity_b) for e in out.edges] == [("toma", "acme")]
    assert [p["frontier"] for _, p in ch.calls] == [["acme"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("entity_a, entity_b", [("Mars", "Mar"), ("repo", "Repos")])
async def test_two_names_that_offer_each_other_as_a_spelling_are_two_entities(
    monkeypatch: pytest.MonkeyPatch, entity_a: str, entity_b: str
) -> None:
    # Each name's other number is the other name; neither is a path until an edge joins them.
    from server.memory.app import facts as facts_handlers

    a, b = entity_a.lower(), entity_b.lower()
    ch = StubCH([[]])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input(entity_a=entity_a, entity_b=entity_b))
    assert not out.found and out.path == [] and (out.entity_a, out.entity_b) == (a, b)
    assert [p["frontier"] for _, p in ch.calls] == [[a]]

    ch = StubCH([[_row(a, b, 2)]])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input(entity_a=entity_a, entity_b=entity_b))
    assert out.found and out.path == [a, b] and out.hops == 1


@pytest.mark.asyncio
async def test_a_path_crosses_a_joined_middle_node(monkeypatch: pytest.MonkeyPatch) -> None:
    # acme—ledger and general ledger—zed, with the map joining `general ledger` to
    # `ledger` and no edge between the two: a walk crosses that cluster as one node, and
    # so must a path. Fails when a step's frontier holds only the stored names it reached.
    from server.memory.app import facts as facts_handlers
    from server.memory.domain.entity_identity import MapRow
    from server.memory.store import entity_identity

    async def map_rows(*_a: Any, names: list[str], **_kw: Any) -> dict[str, MapRow]:
        join = MapRow("general ledger", "ledger")
        return {join.mention: join} if join.mention in names else {}

    async def members_of(*_a: Any, heads: list[str], **_kw: Any) -> Any:
        return ({"ledger": ["general ledger"]} if "ledger" in heads else {}), set()

    monkeypatch.setattr(entity_identity, "map_rows", map_rows)
    monkeypatch.setattr(entity_identity, "members_of", members_of)
    ch = StubCH([[_row("acme", "ledger", 3)], [_row("zed", "general ledger", 2)]])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input(entity_a="Acme", entity_b="Zed"))
    assert out.found and out.hops == 2
    assert out.path == ["acme", "ledger", "zed"], "the middle node by its display name"
    edges = [(e.entity_a, e.entity_b) for e in out.edges]
    assert edges == [("acme", "ledger"), ("general ledger", "zed")], "edges keep stored names"
    assert [p["frontier"] for _, p in ch.calls] == [["acme"], ["zed"]]


@pytest.mark.asyncio
async def test_a_frontier_longer_than_one_parameter_is_read_in_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a's second step binds 2,000 names, more than one form field carries. Each part
    # reads its own parents' top-K, and the rows are taken in src order, as one statement
    # orders them: `acme` keeps the parent that sorts first though a later part reached it.
    from server.core.ch_params import fits
    from server.memory.app import facts as facts_handlers

    reached = [f"node {i:04d} " + "x" * 40 for i in reversed(range(2000))]
    ch = StubCH(
        [
            [_row("alice", n) for n in reached],
            [_row("retry storm", "acme"), *(_row("retry storm", f"far {i}") for i in range(2100))],
            [_row(reached[0], "acme")],
            [_row(reached[-1], "acme")],
        ]
    )
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_path(_input(max_hops=3))
    parts = [p["frontier"] for _, p in ch.calls[2:]]
    assert len(parts) == 2 and [n for part in parts for n in part] == reached
    assert all(fits(part) for part in parts)
    assert out.found and out.path == ["alice", reached[-1], "acme", "retry storm"]


def test_join_reaches_a_cluster_by_its_members_parent() -> None:
    a = gp.Side(root="acme")
    assert gp.absorb(a, [_row("acme", "ledger")]) == ["ledger"]
    assert gp.join(a, {"ledger": ("ledger", "general ledger")}) == ["ledger", "general ledger"]
    assert a.frontier == ["ledger", "general ledger"]
    assert a.depth_of("general ledger") == 1
    assert gp.chain_to_root(a, "general ledger")[0] == ["acme", "general ledger"]


def test_a_side_starts_from_every_spelling_and_a_chain_ends_at_the_one_it_reached() -> None:
    a = gp.Side(root="repos", spellings=("repo",))
    assert a.frontier == ["repos", "repo"] and a.visited == {"repos", "repo"}
    assert gp.absorb(a, [_row("repo", "ci"), _row("zed", "x")]) == ["ci"]
    assert a.depth_of("ci") == 1 and a.depth_of("repo") == 0
    assert gp.chain_to_root(a, "ci")[0] == ["repo", "ci"]


def test_facts_path_is_registered_read_only() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import mcp_tools
    from server.transport.mcp_descriptions import TOOL_DESCRIPTIONS

    op = OPERATIONS_BY_NAME["facts.path"]
    ann = mcp_tools._tool_annotations(op)
    assert ann["readOnlyHint"] is True and ann["idempotentHint"] is True
    assert "facts.traverse" in TOOL_DESCRIPTIONS["facts.path"]
