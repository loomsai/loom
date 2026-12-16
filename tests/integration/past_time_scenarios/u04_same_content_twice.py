"""U04, the same content twice: a value, another, and the first one again."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests.integration.past_time_scenarios._harness import Place, Scenario, Store, World, said

A = "the release branch is cut on Mondays"
B = "the release branch is cut on Thursdays"
KEY, SCHEMA = "branch-day", "branch_cut"
DAY = {A: "Monday", B: "Thursday"}


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    writes = [
        await store.set(place, KEY, text, valid_at=store.at(start))
        for text, start in ((A, -300), (B, -200), (A, -100))
    ]
    await store.record_schema(place, SCHEMA, "branch", "day")
    for text, start in ((A, -300), (B, -200), (A, -100)):
        await store.record(
            place, SCHEMA, {"branch": "release", "day": DAY[text]}, valid_at=store.at(start)
        )
    return {"id": writes[0]["memory_id"], "writes": writes}


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    first, second, third = facts["writes"]
    answers = {}
    for as_of, text in ((-250, A), (-150, B), (-50, A)):
        held = await store.exact(place, KEY, as_of, memory_id=facts["id"])
        assert said(held) == text, (as_of, held)
        answers[f"T0{as_of}d"] = text
    # One content hash, two versions and two record times.
    assert first["content_sha256"] == third["content_sha256"] != second["content_sha256"]
    assert first["version"] < second["version"] < third["version"]
    then = await store.get(place, KEY, None, first["recorded_at"])
    now = await store.get(place, KEY, None, third["recorded_at"])
    assert then["content_sha256"] == now["content_sha256"] and then["version"] != now["version"]
    assert then["recorded_at"] != now["recorded_at"]
    history = await store.ok("memory.history", **store.key(place, KEY))
    assert [row["value"] for row in history["rows"]] == [A, B, A], history
    return answers


def _pairs(facts: dict[str, Any]) -> list[tuple[Any, Any]]:
    record_times = [write["recorded_at"] for write in facts["writes"]]
    return [(as_of, k) for as_of in (-250, -150, -50, None) for k in record_times]


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.sound(place, KEY, (A, B), _pairs(facts))
    hits = await store.found(place, KEY, [write["recorded_at"] for write in facts["writes"]])
    # The stored vector is of today's text: the second write's text is found by its
    # words, the third's by the vector.
    assert [hit["matched_on"] for hit in hits[1:]] == ["words", "vector"], hits
    assert B in hits[1]["content_excerpt"] and A in hits[2]["content_excerpt"]
    return {}


async def _ask(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.asked(place, KEY, (A, B), _pairs(facts))
    return {}


async def _record(store: Store, place: Place, facts: dict[str, Any]) -> World:
    answers = {}
    for as_of, text in ((-250, A), (-150, B), (-50, A)):
        rows = await store.records(place, SCHEMA, as_of=as_of)
        assert [row["record"]["day"] for row in rows] == [DAY[text]], (as_of, rows)
        answers[f"T0{as_of}d"] = DAY[text]
    return answers


SCENARIO = Scenario(
    id="U04",
    write=_write,
    checks={"exact": _exact, "search": _search, "ask": _ask, "record": _record},
)
