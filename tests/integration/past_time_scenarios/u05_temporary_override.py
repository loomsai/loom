"""U05, a temporary override: a bounded value over a standing one, written as a plain
set for one user and as a correction for another."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests.integration.past_time_scenarios._harness import Place, Scenario, Store, World, said

A = "the gate code is alder"
B = "the gate code is birch"
KEY = "gate-code"


def _amended(place: Place) -> Place:
    """The user whose override is a correction: a search for one user leaves the
    other's key out."""
    return Place(place.namespace, f"{place.user_id}-amended")


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    await store.set(place, KEY, A, valid_at=store.at(-300))
    plain = await store.set(place, KEY, B, valid_at=store.at(-200), valid_to=store.at(-100))
    await store.set(_amended(place), KEY, A, valid_at=store.at(-300))
    amended = await store.amend(_amended(place), KEY, B, -200, -100)
    return {"k_plain": plain["recorded_at"], "k_amended": amended["recorded_at"]}


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    expected = (
        ("plain", place, -250, A),
        ("plain", place, -150, B),
        # A plain bounded write replaces the standing value: nothing resumes after it.
        ("plain", place, -50, "ended"),
        ("amended", _amended(place), -250, A),
        ("amended", _amended(place), -150, B),
        # The correction wrote the head again above it, so the standing value resumes.
        ("amended", _amended(place), -50, A),
    )
    answers = {}
    for label, where, as_of, text in expected:
        held = await store.exact(where, KEY, as_of)
        assert said(held) == text, (where, as_of, held)
        answers[f"{label} T0{as_of}d"] = text
    return answers


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    for where, k in ((place, facts["k_plain"]), (_amended(place), facts["k_amended"])):
        await store.sound(where, KEY, (A, B), [(as_of, k) for as_of in (-250, -150, -50)])
    for query in (A, B):
        ended = await store.search(place, query, -50)
        assert ended["hits"] == [], ended
    await store.found(_amended(place), KEY, [facts["k_amended"]])
    return {}


async def _ask(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.asked(place, KEY, (A, B), [(as_of, facts["k_plain"]) for as_of in (-150, -50)])
    for query in (A, B):
        ended = await store.ask(place, query, -50)
        assert ended["abstain"] is True and ended["results"] == [], ended
    resumed = await store.ask(_amended(place), A, -50)
    assert resumed["memory_keys"] == [KEY] and resumed["source"] == "synthesized", resumed
    return {}


SCENARIO = Scenario(
    id="U05",
    write=_write,
    checks={"exact": _exact, "search": _search, "ask": _ask},
)
