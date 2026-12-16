"""U08, attribution of then: who wrote a version and from what, as of each record
time."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests.integration.past_time_scenarios._harness import Place, Scenario, Store, World, said

V1 = "the shift rota starts at seven"
V2 = "the shift rota starts at eight"
KEY = "shift-rota"
TRACE = "https://handbook.loom.test/shift-rota"
FIRST, SECOND = "u08-first-writer", "u08-second-writer"


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    first = await store.set(
        place,
        KEY,
        V1,
        source_class="external",
        source_trace=TRACE,
        token=store.token_for(FIRST, roles=["writer"]),
    )
    second = await store.set(place, KEY, V2, token=store.token_for(SECOND, roles=["writer"]))
    return {"id": first["memory_id"], "t1": first["recorded_at"], "t2": second["recorded_at"]}


def _expected(facts: dict[str, Any]) -> tuple[tuple[Any, str, dict[str, str]], ...]:
    first = {"actor": f"process:{FIRST}", "source_class": "external", "status": "active"}
    second = {"actor": f"process:{SECOND}", "source_class": "asserted", "status": "active"}
    return ((facts["t1"], V1, first), (facts["t2"], V2, second))


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    for known_as_of, text, fields in _expected(facts):
        held = await store.exact(place, KEY, None, known_as_of, memory_id=facts["id"])
        assert said(held) == text, held
        assert {name: held[name] for name in fields} == fields, held
    then = await store.get(place, KEY, None, facts["t1"])
    assert then["source_trace"] == TRACE, then
    return {}


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    hits = await store.found(place, KEY, (facts["t1"], facts["t2"]))
    for hit, (_, _, fields) in zip(hits, _expected(facts), strict=True):
        assert {name: hit[name] for name in fields} == fields, hit
    return {}


SCENARIO = Scenario(
    id="U08",
    write=_write,
    checks={"exact": _exact, "search": _search},
)
