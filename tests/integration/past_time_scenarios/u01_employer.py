"""U01, a change and a correction: an employer changes, then the first span is
corrected."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests.integration.past_time_scenarios._harness import (
    SURFACES,
    Place,
    Scenario,
    Store,
    World,
    covered,
    level,
    said,
)

A = "Ana works at Aveiro Freight"
B = "Ana works at Braga Robotics"
C = "Ana worked at Coimbra Mills"
KEY, SCHEMA = "employer", "employment"


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    first = await store.set(place, KEY, A, valid_at=store.at(-400))
    change = await store.set(place, KEY, B, valid_at=store.at(-100))
    correction = await store.amend(place, KEY, C, -400, -100)
    await store.record_schema(place, SCHEMA, "person", "employer")
    await store.record(
        place, SCHEMA, {"person": "ana", "employer": "Aveiro Freight"}, valid_at=store.at(-400)
    )
    await store.record(
        place, SCHEMA, {"person": "ana", "employer": "Braga Robotics"}, valid_at=store.at(-100)
    )
    return {
        "id": first["memory_id"],
        "k_a": first["recorded_at"],
        "k_b": change["recorded_at"],
        "k_c": correction["recorded_at"],
    }


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    k_b, k_c = facts["k_b"], facts["k_c"]
    expected = ((-200, k_b, A), (-200, k_c, C), (-50, k_b, B), (-50, k_c, B), (-200, None, C))
    for as_of, known_as_of, text in expected:
        held = await store.exact(place, KEY, as_of, known_as_of, memory_id=facts["id"])
        assert said(held) == text, (as_of, known_as_of, held)
        for surface in SURFACES[1:]:
            other = await store.read(surface, place, KEY, as_of, known_as_of)
            assert said(other) == text, (surface, as_of, known_as_of, other)
    history = await store.ok("memory.history", **store.key(place, KEY))
    # The correction is marked; the change of employer and the head it wrote again are not.
    assert [row["value"] for row in history["rows"] if row["amend"]] == [C], history
    assert {row["value"] for row in history["rows"] if not row["amend"]} == {A, B}, history
    return {"T0-200d": C, "T0-50d": B}


def _pairs(facts: dict[str, Any]) -> list[tuple[Any, Any]]:
    record_times = (facts["k_a"], facts["k_b"], facts["k_c"])
    return [(as_of, k) for as_of in (-200, -50, None) for k in record_times]


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.sound(place, KEY, (A, B, C), _pairs(facts))
    await store.found(place, KEY, (facts["k_a"], facts["k_b"], facts["k_c"]))
    # An MCP session whose token names the namespace searches it through loom_search.
    token = store.token_for("u01-mcp", namespaces=[place.namespace], roles=["writer"])
    result = await store.mcp("loom_search", {"query": B, "known_as_of": facts["k_c"]}, token=token)
    answer = result["structuredContent"]
    assert result["content"][0]["text"].startswith(covered(answer)["summary"]), result
    hits = [hit for hit in answer["memory"]["results"] if hit["memory_key"] == KEY]
    assert len(hits) == 1 and B in hits[0]["content_excerpt"], answer
    return {}


async def _ask(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.asked(place, KEY, (A, B, C), _pairs(facts))
    return {}


async def _record(store: Store, place: Place, facts: dict[str, Any]) -> World:
    rows = await store.records(place, SCHEMA, as_of=-200)
    assert [row["record"]["employer"] for row in rows] == ["Aveiro Freight"], rows
    # The first record, closed where the second begins.
    assert rows[0]["valid_to"].startswith(store.at(-100).strftime("%Y-%m-%dT%H:%M:%S")), rows
    later = await store.records(place, SCHEMA, as_of=-50)
    assert [row["record"]["employer"] for row in later] == ["Braga Robotics"], later
    return {"T0-200d": "Aveiro Freight", "T0-50d": "Braga Robotics"}


async def _graph(store: Store, place: Place, facts: dict[str, Any]) -> World:
    out = await store.ok("facts.list", namespace=place.namespace, as_of=store.at(-200))
    # The graph is today's projection: a date filters it and the answer says so.
    assert level(out, "graph") == "today_only" and "graph" in covered(out)["todays"], out
    assert covered(out)["complete"] is False
    return {}


SCENARIO = Scenario(
    id="U01",
    write=_write,
    checks={"exact": _exact, "search": _search, "ask": _ask, "record": _record, "graph": _graph},
)
