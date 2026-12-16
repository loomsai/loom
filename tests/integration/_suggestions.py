"""Rows to suggest on, and pending suggestions put straight into the store as the
suggestion pass writes them, for the tests of the ops that read suggestions."""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

from server.memory.domain import link_suggestions as domain
from server.memory.store.rows import MemoryRow, next_version

AGENT = "claude-code"
# The person whose session captured a suggestion's rows: never the suite's own token, so a
# listing reads `said_by_you` false with sign-in and without.
OWNER = "human:ana@example.test"


async def read_back(org: str, namespace: str, keys: list[str]) -> dict[str, MemoryRow]:
    """The live row at each of `keys`, whoever wrote it, with its id and content hash."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.reads import get_many_by_keys
    from server.memory.store.rows import Identity

    anyone = Identity(org=org, namespace=namespace, agent="*", user_id="*", session_id="*")
    rows = await get_many_by_keys(anyone, keys, scope=WHOLE_NAMESPACE)
    return {r.memory_key: r for r in rows}


async def written(org: str, namespace: str, count: int, *, prefix: str = "row") -> list[MemoryRow]:
    """`count` team rows of unrelated text written in one `memory.bulk_set` call, read back
    by key."""
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
    from server.memory.app.bulk_set import handle_memory_bulk_set

    keys = [f"{prefix}/{n:03d}" for n in range(count)]
    await handle_memory_bulk_set(
        MemoryBulkSetInput(
            org=org,
            namespace=namespace,
            agent=AGENT,
            entries=[
                # Random words, so no row reads as a duplicate of another.
                _BulkSetEntry(memory_key=k, value=f"{secrets.token_hex(6)} {secrets.token_hex(6)}")
                for k in keys
            ],
        )
    )
    by_key = await read_back(org, namespace, keys)
    return [by_key[k] for k in keys]


def pending(
    memory: MemoryRow,
    target: MemoryRow | None = None,
    *,
    at: datetime,
    relation: str = "depends_on",
    kind: str = "",
    status: str = "",
    owners: tuple[str, ...] = (OWNER,),
    said_by: str = "assistant",
) -> dict[str, Any]:
    """A pending suggestion bound to its ends as read, made at `at`: a link from `memory`
    to `target`, else the kind suggestion `kind` (with `status`) for `memory`."""
    org, namespace = memory.org, memory.namespace
    if target is None:
        fp = domain.fingerprint_kind(org, namespace, memory.memory_key, kind)
        to_key, relation = "", ""
    else:
        fp = domain.fingerprint_link(org, namespace, memory.memory_key, relation, target.memory_key)
        to_key = target.memory_key
    expires = at + domain.EXPIRY
    return {
        "org": org,
        "namespace": namespace,
        "fingerprint": fp,
        "id": domain.wire_id(fp),
        "type": "kind" if target is None else "link",
        "state": "pending",
        "memory_key": memory.memory_key,
        "memory_id": memory.memory_id,
        "memory_sha256": memory.content_sha256,
        "agent": AGENT,
        "user_id": memory.user_id,
        "session_id": memory.session_id,
        "suggested_kind": kind,
        "suggested_status": status,
        "relation": relation,
        "from_key": memory.memory_key,
        "to_key": to_key,
        "target_key": to_key,
        "target_memory_id": target.memory_id if target else "",
        "target_sha256": target.content_sha256 if target else "",
        "target_user_id": target.user_id if target else "-",
        "reason": f"The text of {memory.memory_key} says so.",
        "quote": "" if target is None else f"quoted from {memory.memory_key}",
        "said_by": said_by,
        "owners": list(owners),
        "capture_id": "capture-1",
        "workstream": "",
        "held": 0,
        "model": "recorded",
        "prompt_version": domain.PROMPT_VERSION,
        "first_seen_at": at,
        "suggested_at": at,
        "expires_at": expires,
        "decided_by": "",
        "decided_at": None,
        "decision_code": "",
        "decision_note": "",
        "retain_until": domain.retain_until("pending", expires_at=expires, now=at, previous=None),
        "version": next_version(),
    }
