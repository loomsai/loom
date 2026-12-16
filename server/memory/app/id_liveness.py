"""Whether a memory cited by its id still exists: live, or merged by a consolidation
into a summary that does."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

import server.memory.store as memory_repo
from server.core.datetimes import to_naive_utc_second
from server.memory.store import consolidation_runs

# A summary merged again into a later summary is followed; a longer chain reads as gone.
# not a setting: the number of reads one call makes is derived from it
MERGE_HOPS_MAX = 3

Pair = tuple[str, str]


def _exists(head: memory_repo.IdHead) -> bool:
    """A head a reader may rest on: superseded and expired heads included."""
    return head.tombstoned_at is None and _readable(head)


def _readable(head: memory_repo.IdHead) -> bool:
    return head.status != "rejected" and not head.redacted


async def live_or_merged(org: str, pairs: Sequence[Pair], *, strong: bool) -> dict[Pair, bool]:
    """For each `(namespace, memory id)`, whether the memory still exists.

    It exists when a head that carries the id is not deleted, rejected or redacted. A
    deleted head is followed through the consolidation run that names the id as a source
    at the head's tombstone second, to the summary that run wrote, which is judged the
    same way, at most `MERGE_HOPS_MAX` times. Anything else is gone: no head, a rejected
    or redacted one, a delete no run explains (its writer's, a run whose row is missing
    or names no ids, a row a run left live that was deleted later, a merged row restored
    and deleted again), or a longer chain. An id held under two keys of one namespace,
    each merged by its own run, follows the run of the lowest run id alone: it reads as
    gone when that run's summary is, though the other run's summary lives.

    At most `MERGE_HOPS_MAX + 1` head reads and `MERGE_HOPS_MAX` ledger reads, however
    many pairs: a head read is a statement for every form field of namespaces, a ledger
    read one for every form field of triples. A failed read raises: no pair is answered
    from one. More than `LIVE_HEADS_IDS_MAX` pairs is a ValueError. It authorizes
    nothing: the caller asks only about namespaces it may read. `strong`: read with
    sequential consistency."""
    if len(pairs) > memory_repo.LIVE_HEADS_IDS_MAX:
        raise ValueError(f"live_or_merged reads at most {memory_repo.LIVE_HEADS_IDS_MAX} pairs")
    out = dict.fromkeys(pairs, False)
    # The id each asked pair stands at, by that (namespace, id): the pairs it answers.
    standing: dict[Pair, list[Pair]] = {}
    for namespace, memory_id in out:
        try:
            at = (namespace, str(UUID(memory_id)))
        except ValueError:
            continue
        standing.setdefault(at, []).append((namespace, memory_id))
    for hop in range(MERGE_HOPS_MAX + 1):
        if not standing:
            break
        heads = await memory_repo.live_heads(
            org,
            sorted({memory_id for _, memory_id in standing}),
            sorted({namespace for namespace, _ in standing}),
            strong=strong,
        )
        deleted: dict[Pair, list[datetime]] = {}
        for head in heads:
            at = (head.namespace, head.memory_id)
            if at not in standing:  # the id, held by a namespace it was not asked in
                continue
            if _exists(head):
                for pair in standing.pop(at):
                    out[pair] = True
            elif head.tombstoned_at is not None and _readable(head):
                deleted.setdefault(at, []).append(to_naive_utc_second(head.tombstoned_at))
        if hop == MERGE_HOPS_MAX:
            break
        successors = await consolidation_runs.merged_into(
            org,
            [(*at, when) for at, times in deleted.items() if at in standing for when in times],
            strong=strong,
        )
        following: dict[Pair, list[Pair]] = {}
        for at, summary_id in successors.items():
            following.setdefault((at[0], summary_id), []).extend(standing.get(at, []))
        standing = following
    return out
