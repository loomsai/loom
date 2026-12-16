"""U02, late evidence: two sources about two spans, arriving in either order."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests.integration.past_time_scenarios._harness import (
    Place,
    Scenario,
    Source,
    Store,
    World,
    said,
)

X = "the depot manager is Xavier"
Y = "the depot manager is Yara"
KEY = "depot-manager"
SOURCES = (Source(X, -300), Source(Y, -100))
WORLD = {-200: X, -50: Y, -350: "no_recorded_assertion"}


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    recorded = await store.arrive(place, KEY, SOURCES, order)
    return {"order": tuple(order), "recorded": recorded}


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    answers = {}
    for as_of, text in WORLD.items():
        held = await store.exact(place, KEY, as_of)
        assert said(held) == text, (as_of, held)
        answers[f"T0{as_of}d"] = said(held)
    if facts["order"] == (1, 0):
        # Before the older evidence arrived, nothing was recorded about its span.
        early = await store.exact(place, KEY, -200, facts["recorded"][0])
        assert said(early) == "no_recorded_assertion", early
    return answers


def _pairs(facts: dict[str, Any]) -> list[tuple[Any, Any]]:
    return [(as_of, k) for as_of in (*WORLD, None) for k in facts["recorded"]]


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.sound(place, KEY, (X, Y), _pairs(facts))
    await store.found(place, KEY, facts["recorded"])
    return {}


async def _ask(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.asked(place, KEY, (X, Y), _pairs(facts))
    return {}


SCENARIO = Scenario(
    id="U02",
    write=_write,
    checks={"exact": _exact, "search": _search, "ask": _ask},
    orders=((0, 1), (1, 0)),
)
