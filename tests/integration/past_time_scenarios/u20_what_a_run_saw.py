"""U20, what a run saw and what it could have seen."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from tests.integration.past_time_scenarios._harness import (
    AGENT,
    Place,
    Scenario,
    Store,
    World,
    covered,
)

READ, UNREAD = "berth-read", "tide-unread"
OLD = "the Sines berth is number twelve"
EDIT = "the Sines berth is number nineteen"
OTHER = "high tide at Peniche is at dawn"


async def _served(store: Store, place: Place, goal: str, text: str) -> str:
    """A closed run that read `READ` and was served `text`: its id."""
    run = await store.ok("run.begin", namespace=place.namespace, agent=AGENT, goal=goal)
    served = await store.post(
        "memory.get", store.key(place, READ), headers={"X-Loom-Run-Id": run["run_id"]}
    )
    assert served.status_code == 200 and served.json()["value"] == text, served.text
    done = {"namespace": place.namespace, "run_id": run["run_id"], "status": "completed"}
    await store.ok("run.complete", **done)
    return str(run["run_id"])


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    await store.set(place, READ, OLD)
    await store.set(place, UNREAD, OTHER)
    run_id = await _served(store, place, "berth a ship", OLD)
    listed = await store.ok("run.list", namespace=place.namespace)
    closed = datetime.fromisoformat(listed["runs"][0]["completed_at"])
    await store.set(place, READ, EDIT)
    later = await _served(store, place, "berth the next ship", EDIT)
    return {"run_id": run_id, "closed": closed, "later_run_id": later}


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    run = {"namespace": place.namespace, "run_id": facts["run_id"]}
    out = await store.ok("run.reliance", **run, include_content=True)
    covered(out)
    assert [item["key"] for item in out["items"]] == [READ], out
    item = out["items"][0]
    revision = item["revisions"][0]
    assert revision["match"] == "hash" and revision["served"]["value"] == OLD, item
    assert revision["served"]["since"] == "changed" and item["now"]["value"] == EDIT, item
    scope = store.scope(place)
    listed = await store.ok("memory.list", **scope, known_as_of=facts["closed"])
    # What the run could have seen at its close: the old text, and the key it never read.
    assert {e["memory_key"]: e["value"] for e in listed["entries"]} == {READ: OLD, UNREAD: OTHER}
    both = sorted([facts["run_id"], facts["later_run_id"]])
    for key, runs in ((READ, both), (UNREAD, [])):
        served = await store.ok("run.list", namespace=place.namespace, served_key=key)
        assert sorted(r["run_id"] for r in served["runs"]) == runs, (key, served)
    when = ["--known-as-of", facts["closed"].isoformat(), "--user-id", place.user_id]
    printed = await store.cli("list", *when, namespace=place.namespace)
    assert {e["memory_key"] for e in printed["entries"]} == {READ, UNREAD}, printed
    report = await store.cli("run", facts["run_id"], "--content", namespace=place.namespace)
    assert [i["key"] for i in report["items"]] == [READ], report
    # The two texts the key was served with, the edit first, each read by one run.
    listing = await store.cli("revisions", READ, namespace=place.namespace)
    assert [r["runs_readable"] for r in listing["revisions"]] == [1, 1], listing
    edit, old = (r["versions"][0] for r in listing["revisions"])
    printed = await store.cli("revisions", READ, namespace=place.namespace, as_json=False)
    assert printed.splitlines()[0] == f"memory  {READ}", printed
    assert [line.split("  ")[0] for line in printed.splitlines()[1:3]] == [edit, old], printed
    sides = await store.cli("compare", READ, old, edit, namespace=place.namespace)
    assert sides["found"] and (sides["baseline"]["versions"], sides["compared"]["versions"]) == (
        [old],
        [edit],
    ), sides
    assert (sides["baseline"]["runs"], sides["compared"]["runs"]) == (1, 1), sides
    return {}


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    await store.found(place, UNREAD, [facts["closed"]])
    await store.found(place, READ, [facts["closed"]])
    return {}


SCENARIO = Scenario(
    id="U20",
    write=_write,
    checks={"exact": _exact, "search": _search},
    commands=frozenset({"list", "run", "revisions", "compare"}),
)
