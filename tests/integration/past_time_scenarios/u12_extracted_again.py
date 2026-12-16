"""U12, a fact extracted again: the same date, a better reading of the source."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests.integration.past_time_scenarios._harness import Place, Scenario, Store, World, said

X = "the contract renews every twelve months"
X2 = "the contract renews every twenty four months"
KEY = "contract-renewal"


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    first = await store.set(place, KEY, X, valid_at=store.at(-30))
    second = await store.set(place, KEY, X2, valid_at=store.at(-30))
    return {"id": first["memory_id"], "t1": first["recorded_at"], "t2": second["recorded_at"]}


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    t1, t2 = facts["t1"], facts["t2"]
    then = await store.exact(place, KEY, None, t1, memory_id=facts["id"])
    assert said(then) == X and then["since"] == "changed", then
    assert then["superseded_at"] == t2.replace(tzinfo=None).isoformat(), (then, t2)
    answers = {}
    for as_of in (-29, -1, 0):
        assert said(await store.exact(place, KEY, as_of, t1)) == X
        held = await store.exact(place, KEY, as_of, t2, memory_id=facts["id"])
        assert said(held) == X2, (as_of, held)
        answers[f"T0{as_of}d"] = said(await store.exact(place, KEY, as_of))
    assert set(answers.values()) == {X2}, answers
    history = await store.ok("memory.history", **store.key(place, KEY))
    assert [row["value"] for row in history["rows"]] == [X2, X], history
    return answers


def _pairs(facts: dict[str, Any]) -> list[tuple[Any, Any]]:
    return [(as_of, facts[k]) for as_of in (-29, None) for k in ("t1", "t2")]


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.sound(place, KEY, (X, X2), _pairs(facts))
    await store.found(place, KEY, (facts["t1"], facts["t2"]))
    return {}


async def _ask(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.asked(place, KEY, (X, X2), _pairs(facts))
    return {}


SCENARIO = Scenario(
    id="U12",
    write=_write,
    checks={"exact": _exact, "search": _search, "ask": _ask},
)
