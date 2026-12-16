"""U18, an event, a snapshot, a rule and a state, as memory keys and as typed
records."""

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

EVENT, BALANCE, RULE, STATE = "launch-event", "ledger-balance", "discount-rule", "line-state"
LAUNCHED = "the Faro ferry route launched"
BALANCES = (
    Source("the ledger closed at ten thousand", -90),
    Source("the ledger closed at twenty thousand", -60),
    Source("the ledger closed at thirty thousand", -30),
)
DISCOUNT = "students ride at half price"
AMBER, GREEN = "the harbour line runs with delays", "the harbour line runs on time"
SCHEMA = "reading"
# What each key answers about a world date, in days from T0.
WORLD = (
    (EVENT, -70, "no_recorded_assertion"),
    (EVENT, -50, LAUNCHED),
    (BALANCE, -75, BALANCES[0].value),
    # Between two snapshot dates, the earlier snapshot.
    (BALANCE, -45, BALANCES[1].value),
    (BALANCE, -10, BALANCES[2].value),
    (RULE, -60, DISCOUNT),
    (RULE, -20, "ended"),
    (STATE, -30, AMBER),
    (STATE, -5, GREEN),
)


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    await store.set(place, EVENT, LAUNCHED, valid_at=store.at(-60))
    recorded = await store.arrive(place, BALANCE, BALANCES, order)
    await store.set(place, RULE, DISCOUNT, valid_at=store.at(-80), valid_to=store.at(-40))
    await store.set(place, STATE, AMBER, valid_at=store.at(-70))
    last = await store.set(place, STATE, GREEN, valid_at=store.at(-10))
    await store.record_schema(place, SCHEMA, "subject", "text")
    typed = (
        (EVENT, LAUNCHED, -60, None),
        *((BALANCE, source.value, source.valid_from, None) for source in BALANCES),
        (RULE, DISCOUNT, -80, -40),
        (STATE, AMBER, -70, None),
        (STATE, GREEN, -10, None),
    )
    for subject, text, start, end in typed:
        dates = {"valid_at": store.at(start), "valid_to": store.at(end) if end else None}
        await store.record(place, SCHEMA, {"subject": subject, "text": text}, **dates)
    return {"recorded": recorded, "k": last["recorded_at"]}


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    answers = {}
    for key, as_of, text in WORLD:
        held = await store.exact(place, key, as_of)
        assert said(held) == text, (key, as_of, held)
        answers[f"{key} T0{as_of}d"] = text
    return answers


async def _record(store: Store, place: Place, facts: dict[str, Any]) -> World:
    answers = {}
    for key, as_of, text in WORLD:
        rows = await store.records(place, SCHEMA, as_of=as_of)
        held = [row["record"]["text"] for row in rows if row["record"]["subject"] == key]
        # A record that had not begun, or has ended, is not among the rows.
        assert held == ([text] if text not in ("no_recorded_assertion", "ended") else []), (
            key,
            as_of,
            rows,
        )
        answers[f"{key} T0{as_of}d"] = text
    return answers


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    texts = {
        EVENT: (LAUNCHED,),
        BALANCE: tuple(source.value for source in BALANCES),
        RULE: (DISCOUNT,),
        STATE: (AMBER, GREEN),
    }
    for key, as_of, _ in WORLD:
        await store.sound(place, key, texts[key], [(as_of, facts["k"])])
    await store.found(place, EVENT, [facts["k"]])
    await store.found(place, STATE, [facts["k"]])
    return {}


SCENARIO = Scenario(
    id="U18",
    write=_write,
    checks={"exact": _exact, "record": _record, "search": _search},
    orders=((0, 1, 2), (2, 0, 1)),
)
