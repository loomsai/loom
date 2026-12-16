"""U03, a future change, amended and cancelled."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from tests.integration.past_time_scenarios._harness import Place, Scenario, Store, World, said

P1 = "the price plan is Pine at nine euros"
P2 = "the price plan is Quartz at twelve euros"
P3 = "the price plan is Reef at eleven euros"
KEY = "price-plan"


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    start = await store.set(place, KEY, P1, valid_at=store.at(-100))
    planned = await store.set(place, KEY, P2, valid_at=store.at(30))
    amended = await store.set(place, KEY, P3, valid_at=store.at(30))
    cancelled = await store.set(place, KEY, P1, valid_at=store.at(30))
    return {
        "id": start["memory_id"],
        "k_start": start["recorded_at"],
        "k_a": planned["recorded_at"],
        "k_b": amended["recorded_at"],
        "k_c": cancelled["recorded_at"],
    }


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    for name in ("k_start", "k_a", "k_b", "k_c"):
        today = await store.exact(place, KEY, 0, facts[name], memory_id=facts["id"])
        assert said(today) == P1, (name, today)
    for name, text in (("k_a", P2), ("k_b", P3), ("k_c", P1)):
        later = await store.exact(place, KEY, 40, facts[name], memory_id=facts["id"])
        assert said(later) == text, (name, later)
    future = {"known_as_of": store.t0 + timedelta(days=1)}
    await store.refused(
        "memory.get", 422, "KNOWN_AS_OF_IN_FUTURE", **store.key(place, KEY), **future
    )
    return {"T0": P1, "T0+40d": P1}


def _pairs(facts: dict[str, Any]) -> list[tuple[Any, Any]]:
    return [(as_of, facts[k]) for as_of in (0, 40, None) for k in ("k_a", "k_b", "k_c")]


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.sound(place, KEY, (P1, P2, P3), _pairs(facts))
    await store.found(place, KEY, (facts["k_a"], facts["k_b"], facts["k_c"]))
    return {}


async def _ask(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.asked(place, KEY, (P1, P2, P3), _pairs(facts))
    return {}


SCENARIO = Scenario(
    id="U03",
    write=_write,
    checks={"exact": _exact, "search": _search, "ask": _ask},
)
