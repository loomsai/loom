"""U11, evidence before the fact: a document is recorded, then the fact derived from
it."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from tests.integration.past_time_scenarios._harness import (
    Place,
    Scenario,
    Store,
    World,
    said,
    stamp_time,
)

URI = "doc://policies/annual-leave"
TEXT = "Annual leave is twenty five days for every employee of the Porto office. " * 4
FACT = "annual leave in the Porto office is twenty five days"
KEY = "annual-leave"


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    document = {"namespace": place.namespace, "source_uri": URI}
    await store.ok("knowledge.add", **document, content=TEXT, title="Annual leave")
    # A read with a record time answers the version stamp the document was recorded at.
    stored = await store.ok("knowledge.get", **document, known_as_of=datetime.now(UTC))
    fact = await store.set(place, KEY, FACT, source_trace=URI, source_class="derived")
    return {"t1": stamp_time(stored["doc_version"]), "t2": fact["recorded_at"]}


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    t1, t2 = facts["t1"], facts["t2"]
    assert t1 < t2
    between = await store.exact(place, KEY, None, t1)
    assert said(between) == "no_recorded_assertion", between
    document = await store.ok(
        "knowledge.get", namespace=place.namespace, source_uri=URI, known_as_of=t1
    )
    assert document["found"] and document["content"] == TEXT, document
    held = await store.exact(place, KEY, None, t2)
    assert said(held) == FACT and (held["source_class"], held["source_trace"]) == ("derived", URI)
    assert held["recorded_at"] == t2.replace(tzinfo=None).isoformat(), held
    printed = await store.cli(
        "document", URI, "--known-as-of", t1.isoformat(), namespace=place.namespace
    )
    assert printed["found"] and printed["content"] == TEXT, printed
    return {}


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.sound(place, KEY, (FACT,), [(None, facts["t1"]), (None, facts["t2"])])
    early = await store.search(place, FACT, None, facts["t1"])
    assert early["hits"] == [], early
    await store.found(place, KEY, [facts["t2"]])
    return {}


SCENARIO = Scenario(
    id="U11",
    write=_write,
    checks={"exact": _exact, "search": _search},
    commands=frozenset({"document"}),
)
