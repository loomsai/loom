"""U10, what changed and for how long: the four kinds of change in one window."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests.integration.past_time_scenarios._harness import (
    Place,
    Scenario,
    Store,
    World,
    covered,
    stamp_time,
)

ADDED, REVISED, DELETED, RESTORED = "added-key", "revised-key", "deleted-key", "restored-key"
KINDS = {ADDED: "added", REVISED: "revised", DELETED: "deleted", RESTORED: "restored"}


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    await store.set(place, REVISED, "the cutoff is noon")
    await store.set(place, DELETED, "the courier is Hermes")
    await store.set(place, RESTORED, "the dock is number four")
    gone = await store.ok("memory.delete", **store.key(place, RESTORED))
    since = stamp_time(gone["version"])
    await store.set(place, ADDED, "the pallet limit is forty")
    await store.set(place, REVISED, "the cutoff is two in the afternoon")
    await store.ok("memory.delete", **store.key(place, DELETED))
    back = await store.set(place, RESTORED, "the dock is number six")
    return {"since": since, "until": back["recorded_at"]}


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    window = {"namespace": place.namespace, "since": facts["since"], "until": facts["until"]}
    out = await store.ok("memory.changes", **window)
    covered(out)
    assert {c["memory_key"]: c["kind"] for c in out["changes"]} == KINDS, out
    assert out["counts"] == {**dict.fromkeys(KINDS.values(), 1), "retired": 0}, out
    history = await store.ok("memory.history", **store.key(place, REVISED))
    newer, older = history["rows"]
    # A version is held from its record time to the record time of the next one.
    assert older["held_for"]["end"] == newer["held_for"]["start"], history
    assert newer["held_for"]["end"] is None, history
    assert older["held_for"]["start"] < older["held_for"]["end"], history
    # A rollback to the instant the window opens would touch the keys that changed.
    plan = await store.ok(
        "namespace.rollback", namespace=place.namespace, as_of=facts["since"], dry_run=True
    )
    assert {step["memory_key"] for step in plan["sample"]} == set(KINDS), plan
    listed = await store.cli(
        "changes", "--since", facts["since"].isoformat(), "--all", namespace=place.namespace
    )
    assert {c["memory_key"]: c["kind"] for c in listed["changes"]} == KINDS, listed
    versions = await store.cli(
        "versions", REVISED, "--user-id", place.user_id, namespace=place.namespace
    )
    assert [row["version"] for row in versions["rows"]] == [newer["version"], older["version"]]
    return {}


SCENARIO = Scenario(
    id="U10",
    write=_write,
    checks={"exact": _exact},
    commands=frozenset({"changes", "versions"}),
)
