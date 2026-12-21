"""The memory.get answer for one stored row. memory.get and memory.bulk_get both build it
here, so a bulk read serves the same fields from the same columns as a point read; a read
at another time builds its answer from the version that decided."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from server.core import pg
from server.core.hashing import served_content_sha256
from server.core.read_envelope import Coverage
from server.identity.app.request_scope import request_narrowed
from server.memory.api.models_crud import MemoryGetOutput, MemorySetInput
from server.memory.api.models_kinds import kind_state
from server.memory.app.serve_line import person_label
from server.memory.domain import fact_scope, memory_stage
from server.memory.domain import lock as _lock
from server.memory.domain import trust as _trust
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.entity_sentinels import public_entities
from server.memory.store.rows import MemoryRow

if TYPE_CHECKING:
    from server.memory.app.past_time import KeyAnswer

# What `memory.get` reports for a row from its lifecycle status.
_STATUS_VERDICT = {
    "active": "clear",
    "conflicted": "conflict",
    "duplicate": "duplicate",
    "superseded": "superseded",
    "rejected": "rejected",
    "tombstoned": "tombstoned",
}


def reads_usage_totals() -> bool:
    """Whether a get lays the usage totals over the head it read. A Postgres head carries
    its folded counters; serving them one fold pass late is accepted."""
    return not pg.enabled()


def verdict_from_status(status: Any, duplicate_of: Any = "") -> str:
    """The verdict a row shows on read, from its lifecycle status (`active` →
    `clear`, `conflicted` → `conflict`, an active row pointing at its original →
    `duplicate`, …)."""
    s = str(status or "")
    if s == "active" and str(duplicate_of or ""):
        return "duplicate"
    return _STATUS_VERDICT.get(s, s)


def row_output(
    row: MemoryRow,
    *,
    sha: str,
    canonical_key: str | None,
    duplicate_of: str,
    superseded_by: str,
    **extra: Any,
) -> MemoryGetOutput:
    """`extra` carries what only memory.get computes (code links, `resolved_from`, recall
    breakdown, conflict verdict)."""
    verification = _trust.verification_state(row.verified_by, row.verified_sha256, sha)
    attested = verification == "human"
    tags = list(row.tags)
    # Read by its tags alone, so a pinned idea gets them too: its edit or a later unpin
    # then keeps it decided.
    undecided_by_tags = (
        memory_stage.stage_of(row.memory_type, tags, person_attested=attested) == "undecided"
    )
    scope, branch = fact_scope.wire_of(tags)
    return MemoryGetOutput(
        found=True,
        canonical_key=canonical_key,
        memory_id=str(row.memory_id),
        value=row.value,
        memory_type=row.memory_type,
        confidence=row.confidence,
        version=row.version,
        created_at=row.created_at,
        updated_at=row.updated_at or row.created_at,
        expires_at=row.expires_at,
        on_expire=row.on_expire,
        expire_reason=row.expire_reason,
        valid_at=row.valid_at,
        valid_to=row.valid_to,
        temporal_anchor=row.temporal_anchor,
        temporal_confidence=row.temporal_confidence,
        char_limit=row.char_limit,
        pinned=row.pinned,
        sensitivity=row.sensitivity,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        status=row.status,
        superseded_by=superseded_by,
        duplicate_of=duplicate_of,
        content_sha256=sha,
        tags=tags,
        entities=public_entities(row.entities),
        recall_count=row.recall_count,
        last_recalled_at=row.last_recalled_at,
        verified_by=row.verified_by,
        actor=row.actor,
        source_class=row.source_class,
        source_trace=trace_body(row.source_trace),
        source_resource_id=row.source_resource_id,
        **_lock.lock_state(row),
        verified_at=row.verified_at,
        verification=verification,
        said_by=memory_stage.said_by_of(tags),
        stage=memory_stage.stage_of(
            row.memory_type, tags, person_attested=attested, pinned=row.pinned
        ),
        kept_tags=memory_stage.adopted_tags(tags, ("user",)) if undecided_by_tags else [],
        kind_state=kind_state(row.memory_type, tags),
        fact_scope=scope,
        fact_branch=branch,
        fact_scope_label=person_label(row.org, tags, row.actor),
        **extra,
    )


def duplicate_of_shown(row: MemoryRow, canonical_key: str | None) -> str:
    """The row's `duplicate_of` id as memory.get shows it. A read bounded to one
    user or session sees it only when the canonical resolved inside that scope:
    otherwise the id may name another user's row, and gone and foreign look alike."""
    dup_of = row.duplicate_of
    if dup_of and not canonical_key and request_narrowed():
        return ""
    return dup_of


def item_fields(answer: KeyAnswer) -> dict[str, Any]:
    """The fields an answer for another time carries about the version it serves: the
    verdict alone when no version is served."""
    decision, row = answer.decision, answer.row
    if not answer.found or row is None:
        return {"verdict": answer.verdict}
    return {
        "verdict": answer.verdict,
        "recorded_at": answer.recorded_at,
        "valid_from": decision.valid_from,
        "valid_basis": decision.valid_basis,
        "since": answer.since,
        "superseded_at": answer.superseded_at,
        "status_dated": decision.status_dated,
        "redacted_at": row.redacted_at if answer.verdict == "redacted" else None,
        "redaction_reason": row.redaction_reason if answer.verdict == "redacted" else None,
        "withheld": "refused" if answer.refused else None,
    }


def past_output(answer: KeyAnswer, coverage: Coverage | None) -> MemoryGetOutput:
    """The memory.get answer for one key at another time. A version that answers is
    served with its own fields; a redacted or refused one with its item fields and no
    value; any other verdict with `found: false`, and its `status` when withdrawn. The
    `sensitivity` is the key's (`KeyAnswer.sensitivity`), never below a later label."""
    row = answer.row
    if not answer.found or row is None:
        status = row.status if answer.verdict == "withdrawn" and row is not None else None
        return MemoryGetOutput(
            found=False, verdict=answer.verdict, status=status, coverage=coverage
        )
    fields = item_fields(answer)
    if answer.serves_value:
        duplicate_of = duplicate_of_shown(row, None)
        out = row_output(
            row,
            sha=served_content_sha256(row.value),
            canonical_key=None,
            duplicate_of=duplicate_of,
            superseded_by="",
            conflict_verdict=verdict_from_status(row.status, duplicate_of),
            coverage=coverage,
            **fields,
        )
        out.sensitivity = answer.sensitivity
        return out
    # Something is recorded and is not shown: the marker says why.
    return MemoryGetOutput(
        found=True,
        memory_id=str(row.memory_id),
        memory_type=row.memory_type,
        version=row.version,
        created_at=row.created_at,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        status=row.status,
        actor=row.actor,
        source_class=row.source_class,
        valid_to=row.valid_to,
        sensitivity=answer.sensitivity,
        coverage=coverage,
        **fields,
    )


def set_input_from_row(row: MemoryRow, **changes: Any) -> MemorySetInput:
    """A `memory.set` of `row` as it stands (its identity, key, value, type and tags), with
    `changes` over it: what a write that changes one thing of a stored row sends."""
    return MemorySetInput(
        org=row.org,
        namespace=row.namespace,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        memory_key=row.memory_key,
        memory_type=row.memory_type,
        value=row.value,
        tags=list(row.tags),
        **changes,
    )
