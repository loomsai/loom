"""memory.consolidate_apply: write the clusters a `memory.consolidate` dry run previewed,
each as previewed, with no merge-model call.

A request names clusters by the hash the dry run answered (`consolidate_hash`). A cluster
is written only while its hash verifies for the caller's identity and every member is
still a candidate holding the text that was previewed; then the summary, its lineage, its
vector and the members' tombstones are the ones `memory.consolidate` writes
(`consolidate._write_canonical`, `consolidate._retire_merged`). Nothing is stored between
the preview and the apply: the request carries the cluster, and the hash binds it.

A resend is safe. A cluster whose summary is stored and whose members are gone answers
`already_applied`; one whose summary is stored beside members still as previewed (a call
cut off between the summary and the tombstones) has those retired and no second summary
written.
"""

from __future__ import annotations

import hmac
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

import server.memory.store as memory_repo
from server.core import governance_journal, leases, org_quota
from server.core.ch import sequential_reads
from server.core.errors import OverloadedError
from server.core.hashing import hash_text, sha256_value
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_admin import (
    ConsolidateApplyCluster,
    ConsolidateApplyResult,
    MemoryConsolidateApplyInput,
    MemoryConsolidateApplyOutput,
)
from server.memory.app import consolidate, suite_holds
from server.memory.app.drops import record_drop
from server.memory.domain import merge_guard
from server.memory.domain.consolidate_hash import cluster_hash
from server.memory.domain.delete_marks import trace_body

log = logging.getLogger(__name__)

# `leases.holding` ends a claim's work at 0.4 of its TTL (48 s here) and one statement
# at 0.15 (18 s).
# not a setting: `_APPLY_SECONDS` is set against it
_CLAIM_TTL_S = 120
# No cluster starts this long after the claim was asked for, so the last one started
# still ends, one statement at its bound included, inside the claim's 48 s.
# not a setting: it follows from the claim's bounds
_APPLY_SECONDS = 30
# The wait a refused caller is told: a short apply has ended by then.
# not a setting: the longest apply ends inside the claim's 48 s
_RETRY_AFTER_S = 5

APPLIED = "applied"
ALREADY_APPLIED = "already_applied"
SKIPPED = "skipped"
FAILED = "failed"

# Why a cluster was skipped. `changed`: its hash does not verify for this identity, or a
# member is no longer the candidate that was previewed. A caller previews again.
CHANGED = "changed"
UNSAFE_MERGE = "unsafe_merge"
CHECKS_REQUIRED = "checks_required"
NOT_REACHED = "not_reached"
# An applied cluster one of whose members changed while the summary was written.
MEMBERS_LEFT_LIVE = "members_left_live"


def apply_audit_subject(
    input: MemoryConsolidateApplyInput, response: dict[str, Any]
) -> dict[str, Any]:
    """What the audit row records: the identity and each cluster's hash, outcome and
    keys. Never a memory's text or the summary's."""
    return {
        "agent": input.agent,
        "user_id": input.user_id,
        "clusters": [
            {
                "cluster_hash": str(c["cluster_hash"]),
                "status": str(c["status"]),
                "reason": str(c["reason"]),
                "canonical_key": str(c["canonical_key"]),
                "retired_keys": [str(k) for k in c["retired_keys"]],
            }
            for c in response["clusters"]
        ],
    }


def _answer(
    sent: ConsolidateApplyCluster,
    status: str,
    reason: str = "",
    *,
    canonical_key: str = "",
    retired_keys: list[str] | None = None,
) -> ConsolidateApplyResult:
    return ConsolidateApplyResult(
        cluster_hash=sent.cluster_hash,
        status=status,
        reason=reason,
        canonical_key=canonical_key,
        retired_keys=retired_keys or [],
    )


def _verifies(input: MemoryConsolidateApplyInput, sent: ConsolidateApplyCluster) -> bool:
    """Whether the hash sent is the one a dry run under this identity answered for
    exactly these members, this key and this text."""
    expected = cluster_hash(
        consolidate._hash_key(),
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        members=[(m.memory_id, m.memory_key, m.content_sha256) for m in sent.members],
        canonical_key=sent.canonical_key,
        canonical_value=sent.canonical_value,
    )
    return hmac.compare_digest(expected, sent.cluster_hash)


async def _summary_there(
    input: MemoryConsolidateApplyInput, sent: ConsolidateApplyCluster
) -> memory_repo.MemoryRow | None:
    """The row that holds the summary of `sent`: the live head at the previewed key, or at
    the cluster's own key, that holds the previewed text as a consolidation wrote it. None
    when neither does. An earlier apply of `sent` stored it, unless it is a member that is
    still as previewed (`_apply`)."""
    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=consolidate._CANONICAL_SESSION,
    )
    text_sha = sha256_value(sent.canonical_value)
    own_key = consolidate._cluster_key(
        sent.canonical_key, [{"memory_id": m.memory_id} for m in sent.members]
    )
    for key in (sent.canonical_key, own_key):
        head = await memory_repo.get_by_key(
            identity, memory_key=key, fresh=True, strong=True, scope=WHOLE_NAMESPACE
        )
        if (
            head is not None
            and head.tombstoned_at is None
            and hash_text(head.content_sha256) == text_sha
            and trace_body(head.source_trace) == "memory.consolidate"
        ):
            return head
    return None


async def _record(
    ch: Any,
    input: MemoryConsolidateApplyInput,
    cluster: list[dict[str, Any]],
    *,
    merged_keys: list[str],
    output_memory_key: str,
    memory_type: str,
    started: float,
    status: str,
    failure_reason: str,
    source_memory_ids: list[str],
    output_memory_id: str | None,
    ran_at: datetime,
) -> None:
    """The run `memory.consolidate` records for a cluster, with no model named and no
    token counted: none was asked."""
    await consolidate._record_consolidation_run(
        ch,
        input,
        merged_keys=merged_keys,
        cluster_size=len(merged_keys),
        cluster_cohesion=consolidate._cluster_cohesion(cluster, consolidate._cos),
        output_memory_key=output_memory_key,
        memory_type=memory_type,
        llm=None,
        llm_result=None,
        duration_ms=int((time.monotonic() - started) * 1000),
        status=status,
        failure_reason=failure_reason,
        source_memory_ids=source_memory_ids,
        output_memory_id=output_memory_id,
        ran_at=ran_at,
    )


def _retired_keys(cluster: list[dict[str, Any]], retired: consolidate._Retired) -> list[str]:
    key_of = {str(r["memory_id"]): str(r["memory_key"]) for r in cluster}
    return [key_of[i] for i in retired.ids if i in key_of]


async def _write(
    ch: Any,
    embedder: Any,
    input: MemoryConsolidateApplyInput,
    sent: ConsolidateApplyCluster,
    cluster: list[dict[str, Any]],
    *,
    now: datetime,
    started: float,
) -> ConsolidateApplyResult:
    """The previewed summary written over `cluster` (every member, as read now, oldest
    first) and the members retired, as `memory.consolidate` does both."""
    merged_keys = [str(r["memory_key"]) for r in cluster]
    # The guard that passed the preview, on the texts as they are read now.
    verdict = merge_guard.merge_preserves(
        [str(r.get("value") or "") for r in cluster], sent.canonical_value
    )
    if not verdict.ok:
        return _answer(sent, SKIPPED, UNSAFE_MERGE)
    try:
        # The members are retired next: the summary adds no head to the org's count.
        with org_quota.retiring(len(cluster)):
            canonical_row = await consolidate._write_canonical(
                ch,
                input,
                embedder,
                cluster,
                canonical_key=sent.canonical_key,
                canonical_value=sent.canonical_value,
                now_naive=now,
                claimed=set(),  # clusters are written one at a time: each reads the last's rows
            )
    except consolidate._HeldSince:
        return _answer(sent, SKIPPED, CHANGED)  # a member moved between the read and the write
    except consolidate._Unmerged as e:
        log.warning("memory.consolidate_apply: cluster %s not merged: %s", merged_keys, e.drop)
        record_drop(
            input.org,
            input.namespace,
            "consolidate.merge",
            e.drop,
            item=",".join(merged_keys),
            n=len(cluster),
        )
        await _record(
            ch,
            input,
            cluster,
            merged_keys=merged_keys,
            output_memory_key="",
            memory_type=str(cluster[-1].get("memory_type", "semantic")),
            started=started,
            status="failed",
            failure_reason=e.reason,
            source_memory_ids=[],
            output_memory_id=None,
            ran_at=now,
        )
        return _answer(sent, FAILED, e.drop)
    canonical_key = str(canonical_row["memory_key"])  # the key written
    retired = await consolidate._retire_merged(
        ch, input, cluster, canonical_key=canonical_key, now_naive=now
    )
    await _record(
        ch,
        input,
        cluster,
        merged_keys=merged_keys,
        output_memory_key=canonical_key,
        memory_type=str(canonical_row["memory_type"]),
        started=started,
        status="written",
        failure_reason=(
            f"{consolidate._LEFT_LIVE}changed since the read" if retired.left_live else ""
        ),
        source_memory_ids=retired.ids,
        output_memory_id=str(canonical_row["memory_id"]),
        ran_at=now,
    )
    return _answer(
        sent,
        APPLIED,
        MEMBERS_LEFT_LIVE if retired.left_live else "",
        canonical_key=canonical_key,
        retired_keys=_retired_keys(cluster, retired),
    )


async def _finish(
    ch: Any,
    input: MemoryConsolidateApplyInput,
    sent: ConsolidateApplyCluster,
    summary: memory_repo.MemoryRow,
    previewed: dict[str, dict[str, Any]],
    cover: suite_holds.Cover,
    *,
    now: datetime,
    started: float,
) -> ConsolidateApplyResult:
    """A cluster whose summary is stored: `already_applied` when no other member is still
    as previewed; else those are retired and no second summary is written. A member that
    is live and not as previewed makes the cluster `changed`."""
    holder = str(summary.memory_id)  # a member's id when the summary took its key
    canonical_key = str(summary.memory_key)
    others = [m for m in sent.members if m.memory_id != holder]
    left = [previewed[m.memory_id] for m in others if m.memory_id in previewed]
    absent = [m.memory_id for m in others if m.memory_id not in previewed]
    # One read for every member not as previewed: one still live makes the cluster `changed`.
    if absent and await memory_repo.heads_by_ids(input.org, input.namespace, absent, strong=True):
        return _answer(sent, SKIPPED, CHANGED)
    if not left:
        return _answer(sent, ALREADY_APPLIED, canonical_key=canonical_key)
    if any(cover.covers(str(r["memory_key"])) for r in left):
        return _answer(sent, SKIPPED, CHECKS_REQUIRED)
    left.sort(key=lambda r: r["created_at"])
    cluster = list(left)
    if any(m.memory_id == holder for m in sent.members):
        # The row the summary was written over, so its retirement finishes as the first
        # call's would: the replaced value's chunks go, the row stays.
        cluster.append(
            {
                "memory_id": holder,
                "memory_key": canonical_key,
                "session_id": consolidate._CANONICAL_SESSION,
                "content_sha256": summary.content_sha256,
            }
        )
    retired = await consolidate._retire_merged(
        ch, input, cluster, canonical_key=canonical_key, now_naive=now
    )
    await _record(
        ch,
        input,
        left,
        merged_keys=[m.memory_key for m in sent.members],
        output_memory_key=canonical_key,
        memory_type=str(summary.memory_type),
        started=started,
        status="written",
        failure_reason=(
            f"{consolidate._LEFT_LIVE}changed since the read" if retired.left_live else ""
        ),
        source_memory_ids=retired.ids,
        output_memory_id=holder,
        ran_at=now,
    )
    return _answer(
        sent,
        APPLIED,
        MEMBERS_LEFT_LIVE if retired.left_live else "",
        canonical_key=canonical_key,
        retired_keys=_retired_keys(left, retired),
    )


async def _apply(
    ch: Any,
    embedder: Any,
    input: MemoryConsolidateApplyInput,
    sent: ConsolidateApplyCluster,
    cover: suite_holds.Cover,
) -> ConsolidateApplyResult:
    """One cluster: verified, its members read again, then written, finished or left."""
    started = time.monotonic()
    if not _verifies(input, sent):
        return _answer(sent, SKIPPED, CHANGED)
    # One time a cluster: on its summary, its tombstones and its run row.
    now = datetime.now(UTC).replace(tzinfo=None)
    ids = [m.memory_id for m in sent.members]
    with sequential_reads():
        rows = await consolidate.candidates(
            ch,
            input,
            age_cutoff=now,
            limit=len(ids),
            model=embedder.model_name,
            ids=ids,
            # A member under another key than the one sent is not as previewed anyway.
            keys=[m.memory_key for m in sent.members],
        )
    read = {str(r["memory_id"]): r for r in rows}
    # A member is as previewed when it is still a candidate with the key and text read.
    previewed = {
        m.memory_id: row
        for m in sent.members
        if (row := read.get(m.memory_id)) is not None
        and str(row["memory_key"]) == m.memory_key
        and hash_text(row.get("content_sha256")) == m.content_sha256
    }
    summary = await _summary_there(input, sent)
    whole = len(previewed) == len(sent.members)
    # A summary row that is itself a member as previewed, beside every other member as
    # previewed, is a first apply (or a call cut off before the tombstones): written again.
    if summary is not None and not (whole and str(summary.memory_id) in previewed):
        return await _finish(ch, input, sent, summary, previewed, cover, now=now, started=started)
    if not whole:
        return _answer(sent, SKIPPED, CHANGED)
    # Oldest first, as the merge read them: the summary takes the newest row's type.
    cluster = sorted(previewed.values(), key=lambda r: r["created_at"])
    # A cluster with a key a required regression suite covers is left as it is, as
    # `memory.consolidate` leaves it.
    if any(cover.covers(str(r["memory_key"])) for r in cluster):
        return _answer(sent, SKIPPED, CHECKS_REQUIRED)
    return await _write(ch, embedder, input, sent, cluster, now=now, started=started)


async def handle_memory_consolidate_apply(
    input: MemoryConsolidateApplyInput,
) -> MemoryConsolidateApplyOutput:
    """Apply the clusters sent, one at a time and in the order sent, under one claim of
    the identity, and answer each. The merge model is never asked: a summary costs one
    embedding call, and a summary labelled `high` none."""
    from server.core.ch import get_client
    from server.embedding import get_embedder

    ch = get_client()
    embedder = get_embedder()
    asked = time.monotonic()
    name = "consolidate-apply:" + json.dumps(
        [input.org, input.namespace, input.agent, input.user_id]
    )
    answers: list[ConsolidateApplyResult] = []
    async with leases.holding(name, ttl_s=_CLAIM_TTL_S) as held:
        if not held:
            raise OverloadedError(
                "another merge of these memories is being applied; retry shortly",
                retry_after_s=_RETRY_AFTER_S,
            )
        # Read once a call. A failed read ends the call.
        cover = await suite_holds.required_cover(input.org, input.namespace, ch=ch)
        for sent in input.clusters:
            if time.monotonic() - asked >= _APPLY_SECONDS:
                answers.append(_answer(sent, SKIPPED, NOT_REACHED))  # the caller resends it
                continue
            with governance_journal.not_journalled("memory.consolidate"):
                answers.append(await _apply(ch, embedder, input, sent, cover))
    return MemoryConsolidateApplyOutput(clusters=answers)
