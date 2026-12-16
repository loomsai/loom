"""The entity test of `namespace.summary` and `memory.outline`
(`server.memory.app.graph_entities`): which candidates its second read asks about."""

from __future__ import annotations

from typing import Any

from server.core.ch_params import fits
from server.memory.app import graph_entities
from server.memory.store import graph_reads
from server.observability import metrics
from tests.unit.ch_fake import namespace_identity


class _Hops:
    """Answers each statement of the entity test with the next list of rows, and keeps
    the entities each was sent."""

    def __init__(self, *answers: list[dict[str, Any]]) -> None:
        self.answers = list(answers)
        self.frontiers: list[list[str]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.frontiers.append(list(params["frontier"]))
        return self.answers.pop(0)


async def test_the_second_read_asks_only_about_the_entities_the_first_left_open(
    monkeypatch,
) -> None:
    # Fails when one candidate the first read cannot decide sends every candidate to
    # the statement that tests every pair, or when a short row names its entity.
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_graph_support_reread", lambda *, op: counted.append(op))
    ch = _Hops(
        [
            {"src": "alice", "short": 0},
            {"src": "zed", "short": 1},
            {"src": "yan", "short": 1},
        ],
        [{"src": "yan"}],
    )
    named = await graph_entities._named(
        ch, "memory.outline", "o", "n", ["zed", "alice", "yan", "x"]
    )
    assert named == {"alice", "yan"}
    assert ch.frontiers == [["zed", "alice", "yan", "x"], ["yan", "zed"]]
    assert counted == ["memory.outline"]


async def test_a_first_read_that_decides_every_entity_is_the_only_read(monkeypatch) -> None:
    # Fails when the entity test reads twice with no candidate left open.
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_graph_support_reread", lambda *, op: counted.append(op))
    ch = _Hops([{"src": "alice", "short": 0}])
    assert await graph_entities._named(ch, "namespace.summary", "o", "n", ["alice", "bob"]) == {
        "alice"
    }
    assert ch.frontiers == [["alice", "bob"]] and counted == []
    assert await graph_entities._named(ch, "namespace.summary", "o", "n", []) == set()


async def test_candidates_past_one_form_field_are_tested_in_parts(monkeypatch) -> None:
    # Fails when the entity test binds every candidate in one parameter: ClickHouse
    # refuses a field over `http_max_field_value_size`, and the summary or outline fails.
    monkeypatch.setattr(metrics, "record_graph_support_reread", lambda *, op: None)
    windowed, _whole = graph_reads.named_statements()
    candidates = [f"src/module_{i:05d}/" + "x" * 80 for i in range(1500)]

    class _Parts:
        def __init__(self) -> None:
            self.frontiers: list[tuple[bool, list[str]]] = []

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            first, frontier = sql == windowed, set(params["frontier"])
            self.frontiers.append((first, list(params["frontier"])))
            # The first read leaves every other candidate open; the second names them.
            return [
                {"src": e, "short": int(first and i % 2)}
                for i, e in enumerate(candidates)
                if e in frontier
            ]

    ch = _Parts()
    named = await graph_entities._named(ch, "namespace.summary", "o", "n", candidates)
    assert named == set(candidates)
    first = [f for windowed_read, f in ch.frontiers if windowed_read]
    again = [f for windowed_read, f in ch.frontiers if not windowed_read]
    assert len(first) > 1 and len(again) > 1
    assert all(fits(f) for _, f in ch.frontiers)
    assert [e for f in first for e in f] == candidates
    assert sorted(e for f in again for e in f) == sorted(candidates[1::2])


async def test_hubs_list_a_cluster_once_with_its_names_degrees_summed(monkeypatch) -> None:
    # Fails when two names of one cluster are two hubs, a hidden name is a hub, or the
    # ranking is read only as deep as the answer, so a member past it adds nothing.
    asked: list[int] = []
    ranked = [
        {"entity": "ada", "degree": 5},
        {"entity": "todo", "degree": 4},
        {"entity": "babbage", "degree": 3},
        {"entity": "ada lovelace", "degree": 2},
    ]

    class _Ranking:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            asked.append(params["lim"])
            return ranked

    async def resolved(*_a: Any, **_k: Any) -> Any:
        return namespace_identity({"ada lovelace": "ada"}, hidden=["todo"])

    async def unrelinked(*_a: Any) -> bool:
        return False

    monkeypatch.setattr(graph_entities.graph_support, "applies", unrelinked)
    monkeypatch.setattr(graph_entities.identity, "resolve_stored", resolved)
    hubs = await graph_entities.hubs(_Ranking(), org="o", namespace="n", limit=2)
    assert hubs == [{"entity": "ada", "degree": 7}, {"entity": "babbage", "degree": 3}]
    assert asked == [6]
