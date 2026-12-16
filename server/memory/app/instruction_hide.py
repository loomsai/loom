"""Leaving out of a served answer the memories a repository's instruction file already
carries, and the per-replica caches of the refs that decide it.

A request names its repository with `X-Loom-Repo` and its client with `X-Loom-Client`
(`server.memory.domain.request_repo`). A memory is hidden from it while a `present` or
`kept` ref of that repository holds the memory at its current hash, in a file the
request's client loads (the ref's `loaded_by`). A request with no `X-Loom-Client` hides
only what both clients load; a request with no `X-Loom-Repo` hides nothing. A failed read
of the refs serves every memory. Hiding is a serving decision: no memory is written.

`org_has_refs_cached` answers whether an org holds any ref, so an org that never synced
reads nothing. One cached read per (org, repository) serves both clients. A sync calls
`forget` for its org, so this replica serves what it just wrote; another replica catches up
within the TTL.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from server.core.hashing import hash_text
from server.core.ttl_cache import TtlCache
from server.memory.domain.request_repo import current_request_client, current_request_repo
from server.memory.domain.trust import hash_is_set, row_content_sha256
from server.memory.store import instructions as store
from server.observability import degradations
from server.observability.metrics import record_memory_drop

# A memory as the hide matches a served hit: namespace, agent, user, session, key and the
# hash prefix its marker carries.
StatedKey = tuple[str, str, str, str, str, str]

# (org, repo_id) → the present and kept refs of the repository, each with the bits of the
# clients that load its file.
_PRESENT: TtlCache[tuple[str, str], dict[StatedKey, int]] = TtlCache(
    60.0, name="memory.instruction_refs_present", maxsize=4096, weigh=len, maxweight=500_000
)
# org → whether it holds any ref.
_ORG: TtlCache[str, bool] = TtlCache(60.0, name="memory.instruction_refs_org", maxsize=4096)

# The per-request work counter of the memories left out.
WORK_KEY = "in_instruction_file_dropped"
# The `loom.memory.drops` stage of a memory left out here: a drop stage, not an LLM stage.
DROP_STAGE = "instruction_file"

# One bit per client that can load an instruction file.
CLIENT_BIT = {"claude-code": 1, "codex": 2}
# The bits a request with no `X-Loom-Client` needs: a ref hides only what both load.
BOTH = 3


def client_mask(loaded_by: Iterable[str]) -> int:
    """The bits of the clients in `loaded_by`; 0 for none."""
    return sum(CLIENT_BIT.get(client, 0) for client in set(loaded_by))


@dataclass(frozen=True, slots=True)
class Stated:
    """The memories a request's repository already states, and what the request needs."""

    # key → the bits of the clients that load a file holding the memory at that hash
    masks: Mapping[StatedKey, int]
    # the bit of the request's client, or BOTH when the request named none
    need: int

    def holds(self, key: StatedKey | None) -> bool:
        """Whether a file the request's client loads holds the memory at this hash."""
        return key is not None and (self.masks.get(key, 0) & self.need) == self.need


# What a request hides when it names no repository, or nothing can be read.
NOTHING = Stated({}, BOTH)


async def org_has_refs_cached(org: str) -> bool:
    """Whether the org holds any ref, cached 60 s per replica (raises on a failed read)."""
    has = _ORG.get(org)
    if has is None:
        has = await store.org_has_refs(org)
        _ORG.put(org, has)
    return has


async def _present_masks(org: str, repo_id: str) -> dict[StatedKey, int]:
    """The repository's present and kept refs, each with the bits of the clients that
    load its file, cached 60 s per replica. A watermark row, a declined row and a row no
    client loads hide nothing, so they are left out."""
    masks = _PRESENT.get((org, repo_id))
    if masks is None:
        masks = {}
        for ref in (await store.refs_for_repo(org, repo_id)).values():
            bits = client_mask(ref.loaded_by)
            if ref.state in ("present", "kept") and bits:
                key = (
                    ref.namespace,
                    ref.agent,
                    ref.user_id,
                    ref.session_id,
                    ref.memory_key,
                    ref.content_sha8,
                )
                masks[key] = masks.get(key, 0) | bits
        _PRESENT.put((org, repo_id), masks)
    return masks


async def present_refs(org: str, *, op: str) -> Stated:
    """What the request's repository already states for the request's client. NOTHING
    without `X-Loom-Repo`, for an org with no refs, and when the read fails (noted as a
    partial answer: the memory is served)."""
    repo_id = current_request_repo()
    if not repo_id:
        return NOTHING
    try:
        if not await org_has_refs_cached(org):
            return NOTHING
        masks = await _present_masks(org, repo_id)
    except Exception as e:  # noqa: BLE001 — a failed read serves the memory, never hides it
        degradations.partial(op, "instruction_refs_unread", e)
        return NOTHING
    return Stated(masks, CLIENT_BIT.get(current_request_client(), BOTH))


def stated_key(home_ns: str, hit: Any) -> StatedKey | None:
    """The memory a served hit shows and the hash prefix of the text it shows. A search
    hit carries `_row_identity` and `_row_content_sha256`; a listed row (startup recall,
    pins) carries `row`. None when the hit's leg read no identity or no hash: such a hit
    is always served."""
    who = getattr(hit, "_row_identity", None)
    row = getattr(hit, "row", None)
    if who is None and row is not None:
        who = (row.agent, row.user_id, row.session_id)
    sha = hash_text(getattr(hit, "_row_content_sha256", "")) or (
        row_content_sha256(row) if row is not None else ""
    )
    if who is None or not hash_is_set(sha):
        return None
    # A hit of the request's own namespace may leave `namespace` empty.
    namespace = getattr(hit, "namespace", "") or (row.namespace if row is not None else "")
    agent, user_id, session_id = who
    return (namespace or home_ns, agent, user_id, session_id, str(hit.memory_key), sha[:8])


async def drop_stated(org: str, home_ns: str, hits: list[Any], *, op: str, surface: str) -> int:
    """Remove from `hits`, in place, the memories the request's repository already states
    for its client; how many memories were removed, a memory listed twice (pinned and
    recent) counted once. `surface` names the serving path in the drops metric."""
    if not hits:
        return 0
    refs = await present_refs(org, op=op)
    if not refs.masks:
        return 0
    served: list[Any] = []
    stated: set[StatedKey] = set()
    for hit in hits:
        key = stated_key(home_ns, hit)
        if key is not None and refs.holds(key):
            stated.add(key)
        else:
            served.append(hit)
    if stated:
        hits[:] = served
        record_memory_drop(stage=DROP_STAGE, reason=surface, n=len(stated))
    return len(stated)


def count_stated(work: dict[str, Any], dropped: int) -> None:
    """Add `dropped` to the request's `in_instruction_file_dropped` work counter, which
    is left out while nothing was dropped."""
    if dropped:
        work[WORK_KEY] = int(work.get(WORK_KEY) or 0) + dropped


def _row_stated_key(row: Mapping[str, Any]) -> StatedKey | None:
    """`stated_key` for a memory.for_file row; None when it holds no hash."""
    sha = hash_text(row.get("content_sha256"))
    if not hash_is_set(sha):
        return None
    return (
        str(row["namespace"]),
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
        sha[:8],
    )


def drop_stated_rows(rows: list[dict[str, Any]], refs: Stated) -> tuple[list[dict[str, Any]], int]:
    """memory.for_file's rows without the ones `refs` holds, and how many were left out."""
    if not refs.masks or not rows:
        return rows, 0
    served = [row for row in rows if not refs.holds(_row_stated_key(row))]
    dropped = len(rows) - len(served)
    if dropped:
        record_memory_drop(stage=DROP_STAGE, reason="for_file", n=dropped)
    return served, dropped


def forget(org: str) -> None:
    """After a sync wrote refs for `org`: drop this replica's cached refs of the org."""
    _PRESENT.pop_where(lambda key, _value: key[0] == org)
    _ORG.put(org, True)
