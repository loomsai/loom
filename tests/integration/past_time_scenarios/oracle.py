"""The worked example: a fact, a correction of a bounded past span, and the five reads
that tell the record time from the world time, with the case that has no resumption."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from tests.integration.past_time_scenarios._harness import Place, Store, stamp_time

A = "the support desk is staffed from Aveiro"
B = "the support desk was staffed from Braga"
KEY, PLAIN = "desk", "desk-plain"
COMMANDS = frozenset({"amend"})

# name, key, world date in days from T0, the record time by name, what the key answers.
# The second key is another user's: one user's two keys cannot hold one text.
ROWS = (
    ("before_any_record", KEY, -14, "hour_before", "no_recorded_assertion"),
    ("as_first_recorded", KEY, -14, "set", A),
    ("as_corrected", KEY, -14, "amend", B),
    ("before_the_corrected_span", KEY, -18, "amend", A),
    ("after_the_corrected_span", KEY, -4, "amend", A),
    # A bounded value written with a plain memory.set ends; nothing resumes after it.
    ("no_resumption", PLAIN, -4, "plain", "ended"),
)


def place_of(place: Place, key: str) -> Place:
    """Where `key` lives: the plain key is under a user of its own."""
    return place if key == KEY else Place(place.namespace, f"{place.user_id}-plain")


async def write(store: Store, place: Place) -> dict[str, Any]:
    """A from `T0-20d`, then `T0-16d` to `T0-6d` corrected to B through the command
    line; on the other key the same span is a plain write."""
    first = await store.set(place, KEY, A, valid_at=store.at(-20))
    span = ["--from", store.at(-16).isoformat(), "--to", store.at(-6).isoformat()]
    amended = await store.cli(
        "amend", KEY, "--user-id", place.user_id, *span, "--value", B, namespace=place.namespace
    )
    assert amended["amended"], amended
    other = place_of(place, PLAIN)
    await store.set(other, PLAIN, A, valid_at=store.at(-20))
    plain = await store.set(other, PLAIN, B, valid_at=store.at(-16), valid_to=store.at(-6))
    return {
        "hour_before": store.t0 - timedelta(hours=1),
        "set": first["recorded_at"],
        "amend": stamp_time(amended["head_version"]),
        "plain": plain["recorded_at"],
    }
