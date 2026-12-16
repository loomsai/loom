"""Which store a coding session saved to, as its run carries it.

A coding plugin's close sends `metadata.store_writes`: how many times the agent saved
to Loom (`loom`), how many native memory files it edited (`native`), and how many
native files the client wrote itself (`harness`), each a count or null when the
plugin could not know it. The close keeps them in that shape and stamps the caller
as their `owner`; a read shows them to that person and to the namespace's admins
only, as one person's habits are theirs and their admins' to see.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from server.auth.authz import check_authorized
from server.auth.context import current_auth
from server.memory.app.provenance import session_owner
from server.memory.domain.fact_scope import person_tag
from server.operations.base import Role
from server.tasks.api.models_run import RunRow

STORE_WRITES: Final = "store_writes"
_CLIENTS: Final = frozenset({"claude-code", "codex"})
_COUNTS: Final = ("loom", "native", "harness")
_COUNT_MAX: Final = 10_000  # not a setting: the plugins clamp each count to it


def _count(value: Any) -> int | None:
    """`value` when it is a count in bounds; null (not known) otherwise."""
    return value if type(value) is int and 0 <= value <= _COUNT_MAX else None


def stamp_store_writes(meta: dict[str, Any], incoming: Mapping[str, Any], org: str) -> None:
    """Set `meta`'s store-write counts from the close's metadata `incoming`: its client
    and three counts, each out-of-shape count as null, owned by the caller. Counts of
    another client, or no object, are dropped; a close that sends none keeps the stored
    ones."""
    if STORE_WRITES not in incoming:
        return
    sent = incoming[STORE_WRITES]
    # A client that is not a string is no client: a list or an object cannot be hashed.
    client = sent.get("client") if isinstance(sent, Mapping) else None
    if not isinstance(client, str) or client not in _CLIENTS:
        meta.pop(STORE_WRITES, None)
        return
    meta[STORE_WRITES] = {
        "client": client,
        **{name: _count(sent.get(name)) for name in _COUNTS},
        "owner": person_tag(org, session_owner()),
    }


def _owned(run: RunRow, owner: str) -> bool:
    stored = run.metadata[STORE_WRITES]
    return isinstance(stored, Mapping) and stored.get("owner") == owner


async def _namespace_admin(org: str, namespace: str) -> bool:
    try:
        await check_authorized(current_auth(), Role.ADMIN, org=org, namespace=namespace)
    except Exception:  # noqa: BLE001 — a failed admin check hides the counts
        return False
    return True


async def hide_store_writes(runs: list[RunRow], org: str, namespace: str) -> None:
    """Drop the store-write counts of `runs`, read from `(org, namespace)`, that the
    caller neither owns nor administers. Counts with no owner (stored by a build that
    did not stamp them) are an admin's to see."""
    mine = person_tag(org, session_owner())
    foreign = [run for run in runs if STORE_WRITES in run.metadata and not _owned(run, mine)]
    if not foreign or await _namespace_admin(org, namespace):
        return
    for run in foreign:
        run.metadata.pop(STORE_WRITES, None)
