"""Restated facts: a write that replaces a live value flags the live rows of other keys
that still state the replaced value.

The replaced text rides the write's own embed request, and after the write its vector
is probed as a new write's text is (`conflicts.peer_rows`), against the rows of the
replaced value's type and, when the write changed the key's type, of the new type, each
at its type's threshold, with the policy and allowlist the write was judged by. Each row
within the threshold that does not restate the new value is flagged `conflicted` against
the row that replaced it, one-sided (`conflicts.mark_restaters`): the successor is never
written, so a resolve of the restater decides it alone. Nothing is deleted. A write of a
type with no vectors, or `high`, disputes nothing and probes nothing.

The probe's reads run before the write answers; the mark, which waits for each
restater's key write lock and writes about fifteen statements, runs after it
(`after_write.schedule`): nothing the write answers depends on it. A read that fails
leaves the restaters unflagged and the answer names `restates_unflagged`; a restater
the mark cannot flag (its key lock busy, the successor moved on, a failed write) is logged
and recorded as a `restates.mark` drop.

Probed: `memory.set` and `memory.update_by_id` / `memory.update` over a live value of
their own identity, and a batch's revisions and the rows of other sessions it retires
by key (`newest_wins`). See "A replaced value's restatements" in
docs/features/memory/conflicts-and-refusal.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

import server.memory.store as memory_repo
from server.core import leases
from server.core.ch import get_client
from server.core.error_summary import error_summary
from server.core.hashing import sha256_value_json
from server.core.logging_config import request_id_var
from server.embedding.documents import document_vectors
from server.memory.app import after_write, conflicts, conflicts_ops
from server.memory.app.drops import record_drop
from server.memory.app.provenance import writer_actor
from server.memory.domain import fact_scope, memory_stage
from server.memory.domain.conflicts import (
    APPEND_ONLY_POLICY,
    ConflictResult,
    WriteConfig,
    canonical,
    kept_versions,
    query_max_distance,
)
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.memory_types import JUDGED_ALONE_TYPES, is_embedded
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import conflicts as conflicts_repo
from server.memory.store import key_write_lock
from server.memory.store.conflict_resolver import key_identity
from server.observability import audit, degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.app.bulk_rows import _BulkWriteState
    from server.memory.app.bulk_verdicts import BulkVerdictPlan
    from server.memory.app.search.clock import StageClock
    from server.memory.app.set_commit import _SetWrite
    from server.memory.store import MemoryRow

log = logging.getLogger(__name__)

AUDIT_EVENT: Final = "memory.restates_flagged"
# The drop stage of a restater a mark left unflagged: the response has gone, so no
# `degraded` note can say so.
DROP_STAGE: Final = "restates.mark"


@dataclass(frozen=True, slots=True)
class RestateProbe:
    """One replacement to probe: the row the write built, the replaced row's type, hash
    and vector, and what the write read before it (its config, a batch's floors and
    namespace row), which the probe reads itself only where they lack it."""

    org: str
    namespace: str
    successor_id: str
    successor_key: str
    # memory.set and memory.bulk_set can change a key's type: the probe reads the rows of
    # the replaced value's type, which a write of that value is compared with, and of the
    # successor's, which the conflict resolver can judge against the successor.
    retired_type: str
    successor_type: str
    new_value: str  # the successor's stored value, as written
    successor_sha: str  # the mark writes nothing once the successor moved from it
    retired_sha: str  # the replaced value's, for the audit row
    retired_embedding: list[float]
    user_id: str  # the writer's: the peers are read in its scope
    # The successor's `fact_scope.scope_key`: a restater of another scope key is never
    # flagged (a session override does not put the standing rule out of date).
    write_scope: tuple[str, ...]
    op: str
    cfg: WriteConfig
    # A batch's: each type's (conflict threshold, reach) and the namespace row it read.
    floors: Mapping[str, tuple[float, float]] = field(default_factory=dict)
    namespace_row: Mapping[str, Any] | None = None


# Each probe with the rows its reads kept, for the mark after the response.
type _Marks = list[tuple[RestateProbe, list[dict[str, Any]]]]


def retired_text(retired: MemoryRow, new_value: str) -> str:
    """The text memory.set embeds for `retired`'s value, or "" when `new_value` replaces
    nothing searchable: the same value (by content hash, so keys written in another order
    change nothing), a row judged alone (`JUDGED_ALONE_TYPES`), or a row that has no
    vector."""
    stored = memory_repo.stored_value_text(retired)
    if (
        sha256_value_json(stored) == sha256_value_json(new_value)
        or retired.memory_type in JUDGED_ALONE_TYPES
        or not is_embedded(retired.memory_type, str(retired.sensitivity or ""))
    ):
        return ""
    return embedding_texts(retired.memory_type, retired.value, stored, retired.memory_key)[1]


def set_retired_text(w: _SetWrite) -> str:
    """`retired_text` for a memory.set over its key's live value; "" for a write that
    probes nothing (a dry run, a proposal, a write judged alone, an undecided write or a
    distilled event, a new key), so its embed request carries no extra text."""
    head = w.existing
    if (
        head is None
        or w.input.dry_run
        or w.input.proposed
        or head.status not in SERVED_STATUSES
        or w.input.memory_type in JUDGED_ALONE_TYPES
        or memory_stage.disputes_nothing(w.memory_row)
    ):
        return ""
    return retired_text(head, w.serialized_value)


async def embed_with_retired(
    embedder: Any, texts: list[str], retired: str
) -> tuple[list[list[float]], list[float]]:
    """The vectors of `texts`, and of the replaced text ([] without one), in one provider
    request."""
    if not retired:
        return await document_vectors(embedder, texts, path="memory"), []
    vectors = await document_vectors(embedder, [*texts, retired], path="memory")
    return vectors[:-1], vectors[-1]


def revision_probe(
    retired: MemoryRow,
    successor: Mapping[str, Any],
    retired_embedding: list[float],
    *,
    op: str,
    cfg: WriteConfig,
    floors: Mapping[str, tuple[float, float]] | None = None,
    namespace_row: Mapping[str, Any] | None = None,
) -> RestateProbe | None:
    """The probe of a write that replaced `retired` with the version row `successor` it
    built; None when nothing searchable was replaced or the successor disputes nothing
    (`_disputes`). `floors` and `namespace_row`: what a batch read for its verdicts."""
    if not retired_embedding or not _disputes(successor):
        return None
    return RestateProbe(
        org=str(successor["org"]),
        namespace=str(successor["namespace"]),
        successor_id=str(successor["memory_id"]),
        successor_key=str(successor["memory_key"]),
        retired_type=str(retired.memory_type),
        successor_type=str(successor["memory_type"]),
        new_value=str(successor["value"]),
        successor_sha=str(successor.get("content_sha256") or ""),
        retired_sha=str(retired.content_sha256 or ""),
        retired_embedding=retired_embedding,
        user_id=str(successor["user_id"]),
        write_scope=fact_scope.scope_key(
            successor.get("tags") or (), str(successor.get("session_id") or "")
        ),
        op=op,
        cfg=cfg,
        floors=floors or {},
        namespace_row=namespace_row,
    )


def _disputes(successor: Mapping[str, Any]) -> bool:
    """Whether the row a replacement built disputes other rows: served, decided, not a
    distilled event (`memory_stage.disputes_nothing`), and of a type with vectors that is
    not judged alone, nor `high`. A row with no vector is never compared with another, as
    memory.set's plain insert compares it with none."""
    return (
        str(successor.get("status") or "active") in SERVED_STATUSES
        and successor["memory_type"] not in JUDGED_ALONE_TYPES
        and is_embedded(str(successor["memory_type"]), str(successor.get("sensitivity") or ""))
        and not memory_stage.disputes_nothing(successor)
    )


def candidates(
    rows: list[dict[str, Any]],
    *,
    threshold: float,
    successor_id: str,
    verdict_peer_ids: Collection[str],
    new_value: str,
) -> list[dict[str, Any]]:
    """The peers of the replaced text a replacement flags: unpinned, decided, at or above
    the conflict threshold, neither the successor nor a peer its own verdict named, and not
    a restatement of the new value (its text in another case, spacing or punctuation, or
    its content in another key order)."""
    new_canonical, new_sha = canonical(new_value), sha256_value_json(new_value)
    out = []
    for r in rows:
        mid, value = str(r["memory_id"]), str(r["value"])
        if (
            not r.get("pinned")
            and not r.get("undecided")
            and 1.0 - float(r["dist"]) >= threshold
            and mid != successor_id
            and mid not in verdict_peer_ids
            and canonical(value) != new_canonical
            and sha256_value_json(value) != new_sha
        ):
            out.append(r)
    return out


async def flag_restaters(
    probe: RestateProbe, *, verdict_peer_ids: Collection[str] = ()
) -> asyncio.Task[list[str]] | None:
    """Read the rows that restate the value `probe`'s write replaced, and flag them after
    the response (`_mark_after_response`): the task that flags them, or None when there
    is none. Never raises: the replacement stands."""
    kept = await _read_restaters(probe, verdict_peer_ids)
    return _mark_after_response([(probe, kept)]) if kept else None


async def _read_restaters(
    probe: RestateProbe, verdict_peer_ids: Collection[str]
) -> list[dict[str, Any]]:
    """`_restaters`, or none when a read fails: the restaters stay unflagged, and the
    write's answer names `restates_unflagged`."""
    try:
        return await _restaters(probe, verdict_peer_ids)
    except Exception as e:  # noqa: BLE001 — the replacement stands; restaters stay unflagged
        degradations.partial(probe.op, "restates_unflagged", e)
        log.warning("restates: %s %s: %s", probe.op, probe.successor_key, error_summary(e))
        return []


def _mark_after_response(marks: _Marks) -> asyncio.Task[list[str]] | None:
    """Flag each probe's rows in a task that runs after the response, at most
    `bulk_conflict_check_concurrency` probes at a time: a mark waits for each restater's
    key write lock, and nothing the write answers depends on it."""
    return after_write.schedule(_mark_all(marks), name="memory.restates")


async def _mark_all(marks: _Marks) -> list[str]:
    sem = asyncio.Semaphore(int(settings.bulk_conflict_check_concurrency))

    async def one(probe: RestateProbe, rows: list[dict[str, Any]]) -> list[str]:
        async with sem:
            return await _mark_locked(probe, rows)

    listed = await asyncio.gather(*(one(probe, rows) for probe, rows in marks))
    return [mid for ids in listed for mid in ids]


async def _mark_locked(probe: RestateProbe, rows: list[dict[str, Any]]) -> list[str]:
    """Flag `rows` under their key write locks and record them: the ids flagged against
    the successor, now or before. A row whose lock is not taken is left out (`_key_locks`);
    every row is when the successor has moved from the new value by then, as a later write
    of its key moves it, whose own probe judges the new value and not the replaced one.
    Never raises; it runs after the response, so the rows it leaves unflagged are logged
    and recorded as drops."""
    try:
        async with _key_locks(probe, rows) as locked:
            marked = await _mark(probe, locked) if locked else None
    except Exception as e:  # noqa: BLE001 — the replacement stands; restaters stay unflagged
        log.warning("restates: %s %s: %s", probe.op, probe.successor_key, error_summary(e))
        _dropped(probe, "failed", len(rows))
        return []
    if len(locked) < len(rows):
        why = "their key locks not taken"
        _unflagged(probe, "lock_busy", len(rows) - len(locked), len(rows), why)
    if marked is None:
        return []
    if marked.successor_moved:
        why = "the successor no longer holds the new value"
        _unflagged(probe, "successor_moved", len(locked), len(rows), why)
    return [*marked.flagged, *marked.already]


def _unflagged(probe: RestateProbe, reason: str, n: int, of: int, why: str) -> None:
    log.warning(
        "restates: %s %s: %d of %d restaters left unflagged, %s",
        probe.op,
        probe.successor_key,
        n,
        of,
        why,
    )
    _dropped(probe, reason, n)


def _dropped(probe: RestateProbe, reason: str, n: int) -> None:
    record_drop(probe.org, probe.namespace, DROP_STAGE, reason, item=probe.successor_key, n=n)


@contextlib.asynccontextmanager
async def _key_locks(
    probe: RestateProbe, rows: list[dict[str, Any]]
) -> AsyncIterator[list[dict[str, Any]]]:
    """The rows of `rows` whose key write lock was taken, the locks held over the mark and
    its audit row: a writer of a restater that takes its lock (the conflict resolver
    settling it, another probe's mark) writes it wholly before the mark's read or after its
    insert. Under Postgres that holds for a writer in this process: one on another replica
    can land between, and the mark's commit then refuses (a `failed` drop). Taken in
    lock-name order, as `conflict_resolver._pair_locks` takes a pair's, and all within one
    of the lock's waits: the marks that share a restater land in turn, and a mark whose
    restaters are busy waits one wait in all, not one for each, while it holds the locks it
    took. A row whose lock is not taken in time is left out; the locks after it are still
    tried in order, each for what is left of the wait."""
    locks, org, ns = key_write_lock.key_write_locks, probe.org, probe.namespace
    keys = sorted(
        {key_identity(r) for r in rows}, key=lambda k: key_write_lock.lock_name(org, ns, *k)
    )
    until = time.monotonic() + locks.wait_s
    held: set[tuple[str, str, str, str]] = set()
    async with contextlib.AsyncExitStack() as stack:
        for k in keys:
            with contextlib.suppress(key_write_lock.KeyBusy, leases.LeaseUnavailable):
                left = max(until - time.monotonic(), 0.0)
                await stack.enter_async_context(locks.hold(org, ns, *k, wait_s=left))
                held.add(k)
        yield [r for r in rows if key_identity(r) in held]


async def _restaters(
    probe: RestateProbe, verdict_peer_ids: Collection[str]
) -> list[dict[str, Any]]:
    """The live rows to flag, read while the successor still holds the new value: rows of
    the replaced value's type and, on a retype, of the successor's, each at its type's
    threshold, with the write's policy and allowlist. Each is read here only when the
    write did not read it. A known append_only policy reads nothing."""
    org, ns, cfg = probe.org, probe.namespace, probe.cfg
    policy, ns_row = cfg.policy, probe.namespace_row
    if policy is None:
        ns_row = await conflicts_repo.namespace_write_row(org, ns, ch=get_client())
        policy = conflicts.policy_from(ns_row)
    if policy == APPEND_ONLY_POLICY:
        return []  # under append_only a write disputes no peer
    thresholds = {
        mt: await _threshold(probe, mt, ns_row)
        for mt in dict.fromkeys((probe.retired_type, probe.successor_type))
    }
    heads, *typed = await asyncio.gather(
        memory_repo.heads_by_ids(org, ns, [probe.successor_id], strong=True),
        *(
            conflicts.peer_rows(
                org=org,
                namespace=ns,
                memory_type=mt,
                memory_key=probe.successor_key,
                embedding=probe.retired_embedding,
                # A restatement is flagged at the threshold, never at the resolver's lower floor.
                max_distance=query_max_distance(threshold),
                user_id=probe.user_id,
                write_scope=probe.write_scope,
            )
            for mt, threshold in thresholds.items()
        ),
    )
    head = heads.get(probe.successor_id)
    if (
        head is None
        or head.status not in SERVED_STATUSES
        or memory_repo.stored_value_text(head) != probe.new_value
        or fact_scope.scope_key(head.tags, head.session_id) != probe.write_scope
    ):
        # Replaced, retired or rescoped since the write: the new value is no claim there now.
        return []
    kept = [
        r
        for threshold, rows in zip(thresholds.values(), typed, strict=True)
        for r in candidates(
            rows,
            threshold=threshold,
            successor_id=probe.successor_id,
            verdict_peer_ids=verdict_peer_ids,
            new_value=probe.new_value,
        )
    ]
    kept = await conflicts.without_erased(org, ns, kept)
    if not kept:
        return []
    allowlisted = (
        cfg.allowlisted
        if cfg.allowlisted is not None
        else await conflicts_repo.allowlisted_peers(org, ns, probe.successor_key, ch=get_client())
    )
    return conflicts.without_exempt(kept, allowlisted, probe.new_value)


async def _threshold(
    probe: RestateProbe, memory_type: str, ns_row: Mapping[str, Any] | None
) -> float:
    """The conflict threshold of `memory_type`: the write's when the write was judged at
    that type, else the floor a batch read for it, else read."""
    cfg = probe.cfg
    if cfg.memory_type == memory_type and cfg.threshold is not None:
        return cfg.threshold
    if memory_type in probe.floors:
        return probe.floors[memory_type][0]
    floor = await conflicts.resolve_conflict_floor(
        probe.org, probe.namespace, memory_type, ns_row=ns_row
    )
    return floor[0]


async def _mark(probe: RestateProbe, kept: list[dict[str, Any]]) -> conflicts.MarkedRestaters:
    """Flag `kept` against the successor and record the rows this mark wrote."""
    marked = await conflicts.mark_restaters(
        org=probe.org,
        namespace=probe.namespace,
        successor_id=probe.successor_id,
        successor_sha=probe.successor_sha,
        peer_values={str(r["memory_id"]): str(r["value"]) for r in kept},
    )
    if marked.flagged:
        rows = {str(r["memory_id"]): r for r in kept}
        await audit.emit(
            AUDIT_EVENT,
            org=probe.org,
            namespace=probe.namespace,
            actor=writer_actor(fallback="process:loom") or "process:loom",
            subject={
                "memory_id": probe.successor_id,
                "memory_key": probe.successor_key,
                "content_sha256": probe.successor_sha,
                "retired_sha256": probe.retired_sha,
                "count": len(marked.flagged),
                "flagged": [
                    {
                        **_identity(rows[mid]),
                        "value_sha256": f.value_sha256,
                        "was_conflicted": f.was_conflicted,
                        "version": f.version,
                        "conflict_with": list(f.conflict_with),
                    }
                    for mid, f in marked.flagged.items()
                ],
                "already": [_identity(rows[mid]) for mid in marked.already],
            },
            request_id=request_id_var.get() or "",
        )
        conflicts_ops.forget_review_counts(probe.org, probe.namespace)
    return marked


def _identity(row: Mapping[str, Any]) -> dict[str, str]:
    """A restater as the audit row names it: its id, key and identity, never its value."""
    return {c: str(row[c]) for c in ("memory_id", "memory_key", "agent", "user_id", "session_id")}


async def after_revision(
    probe: RestateProbe | None, landed: ConflictResult | None
) -> asyncio.Task[list[str]] | None:
    """`flag_restaters` for a revision whose verdict `landed` left it a claim of its own,
    leaving out the peers that verdict already flagged."""
    if probe is None or landed is None or landed.verdict in ("merge", "duplicate", "rejected"):
        return None
    return await flag_restaters(probe, verdict_peer_ids={p.memory_id for p in landed.peers})


async def after_set(
    w: _SetWrite, conflict_result: ConflictResult, cfg: WriteConfig
) -> asyncio.Task[list[str]] | None:
    """`after_revision` for a memory.set over its key's live value."""
    if w.existing is None:
        return None
    probe = revision_probe(w.existing, w.memory_row, w.retired_embedding, op="memory.set", cfg=cfg)
    return await after_revision(probe, conflict_result)


def _bulk_cap(state: _BulkWriteState) -> int:
    """How many probes a batch runs: its conflict-check cap."""
    cap = state.conflict_check_cap
    return max(int(settings.bulk_conflict_check_max_entries) if cap is None else cap, 0)


def _bulk_policy(state: _BulkWriteState) -> str | None:
    """The batch's conflict policy, from the namespace row it read; None when not read."""
    return conflicts.policy_from(state.namespace_row) if state.namespace_row is not None else None


def bulk_retired_texts(state: _BulkWriteState) -> list[tuple[str, str]]:
    """(memory key, replaced text) of each live searchable value the batch revises, once
    per key, at most the batch's conflict-check cap: the texts ride the batch's one embed
    request. Empty for a batch that probes nothing (an append, a batch of proposals, a
    batch under `append_only`)."""
    if state.strict_append or state.review:
        return []  # neither reaches `flag_bulk`
    if _bulk_policy(state) == APPEND_ONLY_POLICY:
        return []  # `flag_bulk` returns before its probes
    out: dict[str, str] = {}
    for idx, *_ in state.pending:
        row, (entry, serialized, *_rest) = state.memory_rows[idx], state.entry_metas[idx]
        key = str(row["memory_key"])
        retired = state.existing_rows.get(key)
        if (
            key in out
            or retired is None
            or str(row["memory_id"]) != str(retired.memory_id)
            or retired.status not in SERVED_STATUSES
            or str(entry.memory_type) in JUDGED_ALONE_TYPES
            or memory_stage.disputes_nothing(row)
        ):
            continue
        if text := retired_text(retired, serialized):
            out[key] = text
    return list(out.items())[: _bulk_cap(state)]


async def flag_bulk(
    input: MemoryBulkSetInput,
    state: _BulkWriteState,
    plan: BulkVerdictPlan,
    embedder: Any,
    clock: StageClock,
    same_key_pairs: Sequence[tuple[str, str]],
) -> asyncio.Task[list[str]] | None:
    """`flag_restaters` for each value a batch replaced: its revisions, whose replaced texts
    rode the batch's embed request, and the rows of other sessions it retired by key
    (`same_key_pairs`, (loser, winner) ids), whose texts are embedded here in one request.
    At most the conflict-check cap of them, their reads `bulk_conflict_check_concurrency`
    at a time; their marks run in one task after the response, where two marks that share
    a restater run one at a time (`_key_locks`). The task, or None when no row is to be
    flagged. Never raises."""
    policy = _bulk_policy(state)
    if policy == APPEND_ONLY_POLICY:
        return None  # under append_only a write disputes no peer
    try:
        items = await _bulk_items(input, state, embedder, same_key_pairs)
    except Exception as e:  # noqa: BLE001 — the batch stands; restaters stay unflagged
        degradations.partial("memory.bulk_set", "restates_unflagged", e)
        log.warning("restates: memory.bulk_set: %s", error_summary(e))
        return None
    marks = dict(plan.conflict_marks)
    sem = asyncio.Semaphore(int(settings.bulk_conflict_check_concurrency))

    async def one(probe: RestateProbe) -> tuple[RestateProbe, list[dict[str, Any]]]:
        async with sem:
            return probe, await _read_restaters(probe, marks.get(probe.successor_id, ()))

    probes = []
    for retired, successor, vector in items:
        probe = revision_probe(
            retired,
            successor,
            vector,
            op="memory.bulk_set",
            cfg=WriteConfig(policy=policy),
            floors=state.floors,
            namespace_row=state.namespace_row,
        )
        if probe is not None:
            probes.append(probe)
    found = [(probe, rows) for probe, rows in await asyncio.gather(*map(one, probes)) if rows]
    clock.mark("restates")
    return _mark_after_response(found) if found else None


async def _bulk_items(
    input: MemoryBulkSetInput,
    state: _BulkWriteState,
    embedder: Any,
    same_key_pairs: Sequence[tuple[str, str]],
) -> list[tuple[MemoryRow, dict[str, Any], list[float]]]:
    """(replaced row, the batch row that replaced it, the replaced text's vector) for each
    revision of a live value, then each row of another session the batch retired by key."""
    rows = kept_versions(state.memory_rows)
    items = []
    for key, row in rows.items():
        retired, vector = state.existing_rows.get(key), state.retired_vectors.get(key)
        if (
            retired is not None
            and vector
            and str(row["memory_id"]) == str(retired.memory_id)
            and retired.status in SERVED_STATUSES
        ):
            items.append((retired, row, vector))
    by_id = {str(r["memory_id"]): r for r in rows.values()}
    # A winner that disputes nothing probes nothing: its loser's text is not embedded.
    pairs = [
        (loser, winner)
        for loser, winner in same_key_pairs
        if winner in by_id and _disputes(by_id[winner])
    ]
    room = _bulk_cap(state) - len(items)
    if not pairs or room <= 0:
        return items
    losers = await memory_repo.heads_by_ids(
        input.org, input.namespace, [loser for loser, _ in pairs], strong=True
    )
    lost = []
    for loser, winner in pairs:
        head = losers.get(loser)
        if head is None or head.status != "superseded" or str(head.superseded_by or "") != winner:
            continue
        if text := retired_text(head, str(by_id[winner]["value"])):
            lost.append((head, by_id[winner], text))
    lost = lost[:room]
    if lost:
        # The one provider request a batch adds: these losers are known only after its insert.
        vectors = await document_vectors(embedder, [text for *_, text in lost], path="memory")
        items += [(head, row, v) for (head, row, _), v in zip(lost, vectors, strict=True)]
    return items
