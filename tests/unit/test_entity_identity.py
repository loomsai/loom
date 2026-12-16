"""The cluster algebra (`server.memory.domain.entity_identity`): stars read through the
identifier gate and folded back, person cuts, unions and hidden names."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from server.memory.domain.entity_identity import (
    Decision,
    Facts,
    MapRow,
    clusters,
    cut,
    decisions,
    star,
)

_T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _facts(
    joins: dict[str, str],
    *made: Decision,
    degree: dict[str, int] | None = None,
) -> Facts:
    return Facts(
        forward={m: MapRow(m, c) for m, c in joins.items()},
        decisions=decisions(made),
        degree=degree or {},
    )


def _decision(kind: str, entity: str, other: str = "", *, keep: str = "", at: int = 0) -> Decision:
    return Decision(
        decision_id=f"{kind}-{entity}-{other}-{at}",
        kind=kind,
        entity=entity,
        other=other,
        keep=keep,
        actor="admin@example.com",
        decided_at=_T0 + timedelta(seconds=at),
    )


def _names(facts: Facts, name: str, *also: str) -> set[str]:
    universe = {name, *also, *facts.forward, *(r.canonical for r in facts.forward.values())}
    return set(clusters(facts, sorted(universe))[name].readable())


def test_gate_refused_join_reads_separate() -> None:
    facts = _facts({"file-1": "file-2"})
    assert star(facts, "file-1") == "file-1"
    assert _names(facts, "file-1") == {"file-1"}
    joined = _facts({"file-1": "file-2"}, _decision("same", "file-1", "file-2"))
    assert _names(joined, "file-1") == {"file-1", "file-2"}


@pytest.mark.parametrize(
    ("joins", "name", "head"),
    [
        # the second row is refused: the walk stops at issue-123
        ({"issue 123": "issue-123", "issue-123": "issue-124"}, "issue 123", "issue-123"),
        # the longer root passes lib/x.py against pkg/lib/x.py, but the walk stops first
        ({"lib/x.py": "src/lib/x.py", "src/lib/x.py": "pkg/lib/x.py"}, "lib/x.py", "src/lib/x.py"),
        # every hop passes, the ends do not: a/b/cella is judged against its next head
        ({"a/b/cella": "a/b/cellar", "a/b/cellar": "x/a/b/cellar"}, "a/b/cella", "a/b/cella"),
        (
            {"a/b/cell": "a/b/cella", "a/b/cella": "a/b/cellar", "a/b/cellar": "x/a/b/cellar"},
            "a/b/cell",
            "a/b/cella",
        ),
        (
            {"b/cellar": "a/b/cella", "a/b/cella": "a/b/cellar", "a/b/cellar": "x/a/b/cellar"},
            "b/cellar",
            "a/b/cella",
        ),
    ],
)
def test_walk_stops_at_refused_row(joins: dict[str, str], name: str, head: str) -> None:
    facts = _facts(joins)
    assert star(facts, name) == head
    assert star(facts, head) == head


def test_cycle_ends_at_its_smallest_name_from_every_side() -> None:
    two = _facts({"beta": "alpha", "alpha": "beta"})
    assert star(two, "alpha") == star(two, "beta") == "alpha"
    three = _facts({"c": "a", "a": "b", "b": "c"})
    assert {star(three, n) for n in "abc"} == {"a"}


def test_chains_of_two_and_three_hops_read_their_head() -> None:
    facts = _facts({"sarah": "sarah c", "sarah c": "sarah chen", "s chen": "sarah"})
    assert {star(facts, n) for n in ("sarah", "sarah c", "s chen")} == {"sarah chen"}
    # a fourth hop is past the bound until the pass flattens the chain
    longer = _facts({"a": "b", "b": "c", "c": "d", "d": "e"})
    assert star(longer, "a") == "d"


def test_different_cuts_a_member_from_its_head() -> None:
    joins = {"x": "h", "y": "h"}
    facts = _facts(joins, _decision("different", "x", "y"))
    flat = cut(facts, ["x", "y", "h"])
    assert flat == {"x": "x", "y": "h", "h": "h"}
    assert _names(facts, "y") == {"y", "h"}
    assert _names(facts, "x") == {"x"}


def test_different_with_the_head_cuts_the_other_side() -> None:
    facts = _facts({"o": "e", "z": "e"}, _decision("different", "e", "o"))
    assert _names(facts, "e") == {"e", "z"}
    assert _names(facts, "o") == {"o"}


def test_different_on_a_middle_name_cuts_after_the_flatten() -> None:
    # o -> e -> h: cutting raw rows would leave o joined to h through e
    facts = _facts({"o": "e", "e": "h"}, _decision("different", "e", "o"))
    assert _names(facts, "o") == {"o", "h"}
    assert _names(facts, "e") == {"e"}


def test_same_unions_and_a_different_always_wins() -> None:
    same = _decision("same", "sarah", "sarah chen", at=1)
    facts = _facts({}, same)
    assert _names(facts, "sarah", "sarah chen") == {"sarah", "sarah chen"}
    blocked = _facts({}, _decision("different", "sarah", "sarah chen"), same)
    assert _names(blocked, "sarah", "sarah chen") == {"sarah"}


def test_a_different_far_end_is_placed_through_the_map() -> None:
    # y -> h, different(x, y), same(x, h): the union would join x to y's cluster
    facts = _facts(
        {"y": "h"}, _decision("different", "x", "y", at=1), _decision("same", "x", "h", at=2)
    )
    assert _names(facts, "x", "h", "y") == {"x"}


def test_hidden_name_stays_in_the_structure() -> None:
    facts = _facts(
        {"todo": "to-do", "to do": "to-do"},
        _decision("not_entity", "to-do"),
        degree={"todo": 5, "to do": 1},
    )
    group = clusters(facts, ["todo", "to do", "to-do"])
    assert group["todo"] is group["to do"]
    assert set(group["todo"].readable()) == {"todo", "to do"}
    # the head is hidden: the visible member with the highest degree shows the cluster
    assert group["todo"].display_name == "todo"
    assert "to-do" in group["todo"].hidden


def test_display_is_the_newest_same_keep_then_the_heaviest_star() -> None:
    first = _decision("same", "sarah", "sarah chen", keep="entity", at=1)
    second = _decision("same", "sarah", "s. chen", at=2)
    facts = _facts({}, first, second, degree={"sarah chen": 9})
    names = ["sarah", "sarah chen", "s. chen"]
    assert clusters(facts, names)["sarah"].display_name == "s. chen"
    assert clusters(facts, names)["sarah"].same == second
    plain = _facts({"sarah": "sarah chen"}, degree={"sarah": 9, "sarah chen": 1})
    cluster = clusters(plain, ["sarah", "sarah chen"])["sarah"]
    assert cluster.display_name == "sarah chen"
    assert cluster.names == ("sarah chen", "sarah")


def _random_case(rng: random.Random) -> tuple[Facts, list[str]]:
    names = [f"n{i}" for i in range(10)]
    joins = {m: rng.choice(names) for m in rng.sample(names, 6)}
    made = []
    for i in range(rng.randint(0, 4)):
        a, b = rng.sample(names, 2)
        made.append(_decision(rng.choice(["same", "different", "not_entity"]), a, b, at=i))
    made = [
        d if d.kind != "not_entity" else _decision("not_entity", d.entity, at=i)
        for i, d in enumerate(made)
    ]
    return _facts(joins, *made), names


@pytest.mark.parametrize("seed", range(40))
def test_every_member_resolves_to_the_identical_cluster(seed: int) -> None:
    facts, names = _random_case(random.Random(seed))
    found = clusters(facts, names)
    for name, cluster in found.items():
        for member in cluster.names:
            assert found[member] is cluster, (name, member)
