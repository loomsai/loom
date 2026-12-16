"""U14, a person decides: an attestation, an edit, and a rejection with its reason."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from tests.integration.past_time_scenarios._harness import (
    Place,
    Scenario,
    Store,
    World,
    covered,
    said,
    stamp_time,
)

V1 = "the travel budget is forty thousand euros"
EDIT = "the travel budget is fifty thousand euros"
KEY = "travel-budget"
REASON = "the board withdrew the budget"


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    first = await store.set(place, KEY, V1)
    key = store.key(place, KEY)
    stale = await store.post("memory.verify", {**key, "if_match_sha256": "0" * 64})
    assert stale.status_code == 409, stale.text
    attested = await store.ok("memory.verify", **key, if_match_sha256=first["content_sha256"])
    edit = await store.set(place, KEY, EDIT)
    rejected = await store.ok("memory.reject", **key, rejection_reason=REASON)
    return {
        "id": first["memory_id"],
        "k_attested": stamp_time(attested["version"]),
        "k_edit": edit["recorded_at"],
        "k_rejected": datetime.fromisoformat(rejected["rejected_at"]),
        "attested_by": attested["verified_by"],
    }


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    attested = await store.exact(place, KEY, None, facts["k_attested"], memory_id=facts["id"])
    assert said(attested) == V1, attested
    assert attested["verified_by"] == facts["attested_by"] and attested["verified_at"], attested
    assert attested["verification"] != "none", attested
    edited = await store.exact(place, KEY, None, facts["k_edit"], memory_id=facts["id"])
    assert said(edited) == EDIT, edited
    # By key a rejected version is read with its status, as a read with no time field
    # reads it. Asked about a world time it is withdrawn, and a list leaves it out.
    after = facts["k_rejected"]
    rejected = await store.get(place, KEY, None, after)
    assert (said(rejected), rejected["status"]) == (EDIT, "rejected"), rejected
    about = await store.get(place, KEY, after, after)
    assert (about["found"], said(about), about["status"]) == (False, "withdrawn", "rejected"), about
    assert EDIT not in str(about), about
    listed = await store.ok("memory.list", **store.scope(place), known_as_of=after)
    assert listed["entries"] == [] and covered(listed)["complete"], listed
    history = await store.ok("memory.history", **store.key(place, KEY))
    newest = history["rows"][0]
    assert newest["status"] == "rejected", newest
    assert newest["actor"].endswith("scenario-writer"), newest
    # The history names who rejected the key and why; the edit before it has no reason.
    assert newest["rejection_reason"] == REASON, newest
    assert history["rows"][1]["rejection_reason"] is None, history["rows"][1]
    return {}


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.found(place, KEY, (facts["k_attested"], facts["k_edit"]))
    for query in (V1, EDIT):
        after = await store.search(place, query, None, facts["k_rejected"])
        assert after["hits"] == [], after
    return {}


SCENARIO = Scenario(
    id="U14",
    write=_write,
    checks={"exact": _exact, "search": _search},
)
