"""The facts reads over the namespace's identity. facts.traverse (`facts._walk`): a
cluster is one node under its display name, a hidden name is no node and takes no place
in a later hop, and a node's `path` names nodes, so a reader can hang each node off its
parent. facts.list and facts.related (`facts._visible`): rows a hidden far side took
are refilled, at most twice, so a page is not short."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.memory.app.facts import _visible, _walk
from server.memory.app.identity import EntityIdentity
from tests.unit.ch_fake import RecordingCH, identity_has_time

# alice's neighbours: `tom` (joined to `thomas`, which shows) and the hidden hub `todo`;
# the hub neighbours every node, more strongly than their own children.
_EDGES: dict[str, list[tuple[str, int]]] = {
    "alice": [("todo", 9), ("tom", 5)],
    "tom": [("todo", 8), ("x", 3), ("w", 2)],
    "thomas": [("todo", 7), ("y", 2)],
}
_CLUSTER = {"tom": ("thomas", "tom", "thomas"), "thomas": ("thomas", "thomas", "tom")}
_HIDDEN = {"todo"}


def _hops(edges: Mapping[str, list[tuple[str, int]]], top_k: int, calls: list[dict[str, Any]]):
    """A hop as the SQL answers it: each frontier name's `top_k` strongest neighbours
    that are not in `visited`."""

    async def hop(frontier: list[str], visited: list[str]) -> list[dict[str, Any]]:
        calls.append({"frontier": list(frontier), "visited": list(visited)})
        rows = []
        for src in frontier:
            kept = [(d, co) for d, co in edges.get(src, []) if d not in visited][:top_k]
            rows += [{"src": src, "dst": d, "pair_co_occur": co} for d, co in kept]
        return rows

    return hop


async def _see(names: list[str]) -> dict[str, tuple[str, ...]]:
    return {n: tuple(dict.fromkeys(_CLUSTER.get(n, (n,)))) for n in names if n not in _HIDDEN}


async def test_a_joined_node_is_one_node_and_its_children_hang_off_it() -> None:
    """`tom` shows as `thomas`; its children's `path[-2]` names that node, and the hidden
    hub `todo` never takes a child's place. Fails when the path keeps the stored name
    (the dashboard then drops the subtree) or a hidden name fills the top-K."""
    calls: list[dict[str, Any]] = []
    seed, nodes, truncated, _ = await _walk(
        _hops(_EDGES, top_k=2, calls=calls),
        seed_spellings=["alice"],
        max_hops=2,
        max_nodes=10,
        see=_see,
    )
    assert seed == "alice" and not truncated
    by_entity = {n.entity: n for n in nodes}
    assert set(by_entity) == {"thomas", "x", "w", "y"}, "todo hidden; tom and thomas one"
    assert by_entity["thomas"].spellings == ["tom"]
    assert by_entity["thomas"].path == ["alice", "thomas"]
    for child in ("x", "w", "y"):
        assert by_entity[child].path == ["alice", "thomas", child]
        assert by_entity[child].path[-2] in by_entity
    assert "todo" in calls[1]["visited"], "a hidden name is skipped by later hops"
    assert {"tom", "thomas"} == set(calls[1]["frontier"])


async def test_two_names_of_one_cluster_in_one_hop_make_one_node() -> None:
    """Both stored names reached in the same hop: one node listing both, and the room
    counts nodes, not rows. Fails when the second name is a second node or the walk
    reports a cut it did not make."""
    edges = {"alice": [("tom", 5), ("thomas", 4)]}
    calls: list[dict[str, Any]] = []
    _, nodes, truncated, _ = await _walk(
        _hops(edges, top_k=5, calls=calls),
        seed_spellings=["alice"],
        max_hops=1,
        max_nodes=1,
        see=_see,
    )
    [node] = nodes
    assert node.entity == "thomas" and node.spellings == ["tom", "thomas"]
    assert not truncated


async def test_a_name_joined_after_its_node_is_listed_once() -> None:
    """A stored name the identity joins to a node of an earlier hop adds itself to that
    node's spellings once, and joins `visited` so the next hop does not bring it back.
    Fails when it is listed again at every hop."""
    edges = {
        "alice": [("tom", 5)],
        "tom": [("t.s", 3), ("z", 2)],
        "z": [("t.s", 1)],
    }
    cluster = {"tom": ("tom",), "t.s": ("tom", "t.s"), "z": ("z",)}
    calls: list[dict[str, Any]] = []

    async def see(names: list[str]) -> dict[str, tuple[str, ...]]:
        return {n: cluster[n] for n in names}

    _, nodes, _, _ = await _walk(
        _hops(edges, top_k=5, calls=calls),
        seed_spellings=["alice"],
        max_hops=3,
        max_nodes=10,
        see=see,
    )
    tom, z = nodes
    assert tom.entity == "tom" and tom.spellings == ["tom", "t.s"]
    assert z.entity == "z"
    assert len(calls) == 3 and "t.s" in calls[2]["visited"]


async def test_rows_a_hidden_far_side_took_are_refilled(monkeypatch: Any) -> None:
    """A page of 3 neighbours where the hidden `todo` and `the team` rank first: the
    statement is read again with a larger limit, and the page holds 3 visible rows.
    Fails when the hidden rows leave the page short."""
    identity_has_time(monkeypatch)
    ranked = ["todo", "the team", "acme", "globex", "initech", "umbrella"]
    limits: list[int] = []

    async def read(lim: int) -> list[dict[str, Any]]:
        limits.append(lim)
        return [{"neighbor": n} for n in ranked[:lim]]

    ch = RecordingCH(strict=False).on(
        "SELECT DISTINCT name FROM loom.entity_decisions",
        lambda _sql, p: [{"name": n} for n in p["names"] if n in {"todo", "the team"}],
    )
    rows, cut = await _visible(
        read, 3, EntityIdentity("o", "n"), sides=("neighbor",), op="t", ch=ch
    )
    assert [r["neighbor"] for r in rows] == ["acme", "globex", "initech"] and not cut
    assert limits == [3, 6]
    names_read = [s.params["names"] for s in ch.statements("SELECT DISTINCT name")]
    assert names_read == [["acme", "the team", "todo"], ["globex", "initech", "umbrella"]]

    limits.clear()
    rows, cut = await _visible(
        read, 10, EntityIdentity("o", "n"), sides=("neighbor",), op="t", ch=ch
    )
    assert len(rows) == 4 and limits == [10], "a store with no more rows is read once"
    assert not cut


async def test_the_refill_stops_after_two_rereads_and_says_so(monkeypatch: Any) -> None:
    """A hidden hub that holds the top of the store: the statement is read at most three
    times (the limit, twice it, four times it), and the short page says more may be
    left. Fails when the refill doubles until the store runs out."""
    identity_has_time(monkeypatch)
    ranked = [f"noise {i}" for i in range(100)] + ["acme"]
    limits: list[int] = []

    async def read(lim: int) -> list[dict[str, Any]]:
        limits.append(lim)
        return [{"neighbor": n} for n in ranked[:lim]]

    ch = RecordingCH(strict=False).on(
        "SELECT DISTINCT name FROM loom.entity_decisions",
        lambda _sql, p: [{"name": n} for n in p["names"] if n.startswith("noise")],
    )
    rows, cut = await _visible(
        read, 2, EntityIdentity("o", "n"), sides=("neighbor",), op="t", ch=ch
    )
    assert rows == [] and cut
    assert limits == [2, 4, 8]
