"""U09, dates that are not stated: a stated date, an anchor, and neither."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from tests.integration.past_time_scenarios._harness import (
    Place,
    Scenario,
    Store,
    World,
    covered,
    gap_reasons,
)

STATED, ANCHOR, NEITHER = "audit-stated", "audit-anchor", "audit-undated"
TEXT = {
    STATED: "the audit of the north warehouse passed in spring",
    ANCHOR: "the payroll ledger audit was signed by Odete",
    NEITHER: "badge reader logs are kept one year for the audit trail",
}
BASIS = {STATED: "stated", ANCHOR: "anchor", NEITHER: "first_write"}


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    await store.set(place, STATED, TEXT[STATED], valid_at=store.at(-80))
    anchor = store.at(-90).isoformat()
    entry = {"memory_key": ANCHOR, "value": TEXT[ANCHOR], "temporal_anchor": anchor}
    scope = store.scope(place)
    bulk = await store.ok("memory.bulk_set", **scope, entries=[entry])
    assert [w["memory_key"] for w in bulk["written"]] == [ANCHOR], bulk
    await store.set(place, NEITHER, TEXT[NEITHER])
    return {}


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    now = datetime.now(UTC)
    for key, basis in BASIS.items():
        held = await store.exact(place, key, now)
        assert (held["verdict"], held["valid_basis"]) == ("value", basis), held
    undated = await store.get(place, NEITHER, now)
    # With no date from its writer, the value holds from its first write.
    assert undated["valid_from"].rstrip("Z") == undated["created_at"], undated
    scope = store.scope(place)
    listed = await store.ok("memory.list", **scope, as_of=now)
    assert {e["memory_key"]: e["valid_basis"] for e in listed["entries"]} == BASIS, listed
    assert covered(listed)["valid_basis"] == {"stated": 1, "anchor": 1, "first_write": 1}
    assert "date_not_stated" in gap_reasons(listed) and covered(listed)["complete"] is False
    only = await store.ok("memory.list", **scope, as_of=now, stated_dates_only=True)
    assert [e["memory_key"] for e in only["entries"]] == [STATED], only
    assert "date_not_stated" in gap_reasons(only), only
    for key in (ANCHOR, NEITHER):
        withheld = await store.get(place, key, now, stated_dates_only=True)
        assert withheld["verdict"] == "no_recorded_assertion", withheld
    return {}


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    now = datetime.now(UTC)
    query = "audit"
    every = await store.search(place, query, now)
    assert {hit["memory_key"]: hit["valid_basis"] for hit in every["hits"]} == BASIS, every
    assert "date_not_stated" in gap_reasons(every), every
    only = await store.search(place, query, now, stated_dates_only=True)
    assert [hit["memory_key"] for hit in only["hits"]] == [STATED], only
    return {}


SCENARIO = Scenario(
    id="U09",
    write=_write,
    checks={"exact": _exact, "search": _search},
)
