"""What a copy rule does with one source memory it selected. Pure.

A selected memory is first checked against the rows a rule never copies
(`source_exclusion`). One that passes is judged against the destination's rows at its
key (`destination_outcome`). The copy of a source memory is the destination's
namespace-wide row under the source's key whose lineage names that memory, whoever
made it: a rule's run and a copy made by hand are told apart nowhere.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, NamedTuple

from server.memory.domain.copy_rules import UNCOPIED_TYPES
from server.memory.domain.definition_check import liveness_lapse
from server.memory.domain.proposal_review import pending_review
from server.memory.domain.sensitivity import HIGH
from server.memory.domain.trust import hash_is_set

Exclusion = Literal[
    "pending_review", "not_served", "sensitive", "redacted", "type_not_copied", "is_a_copy"
]
# `applied` and `failed` are a real run's: the proposal it wrote, and a write that
# failed and the next run tries again.
Status = Literal["would_apply", "noop", "refused", "already_copied", "applied", "failed"]

# The identity a copy is written under: the namespace's own row, of no agent, user or
# session.
_COPY_IDENTITY = ("-", "-", "-")


class Outcome(NamedTuple):
    status: Status
    # Why a `noop`, `refused` or `failed` memory is not written; blank otherwise.
    reason: str
    # The id of this source's copy in the destination, a deleted one included; blank
    # when the destination holds none.
    target_memory_id: str


def source_exclusion(row: Any, *, now: datetime) -> Exclusion | None:
    """Why a rule never copies `row`, the first reason that applies, or None. `now` is
    naive UTC."""
    if pending_review(row):
        return "pending_review"
    lapse = liveness_lapse(
        status=row.status,
        invalid_at=row.invalid_at,
        expires_at=row.expires_at,
        valid_to=row.valid_to,
        now=now,
    )
    if lapse is not None:
        return "not_served"
    if row.sensitivity == HIGH:
        return "sensitive"
    if row.redacted_at is not None:
        return "redacted"
    if row.memory_type in UNCOPIED_TYPES:
        return "type_not_copied"
    # A copy of a copy would name the copy as its source, and the first source's
    # edits, deletion and erasure would no longer reach it.
    if row.cross_promoted_from_namespace:
        return "is_a_copy"
    return None


def _is_copy_of(source: Any, held: Mapping[str, Any]) -> bool:
    return (
        (held["agent"], held["user_id"], held["session_id"]) == _COPY_IDENTITY
        and str(held.get("cross_promoted_from_memory_id") or "") == str(source.memory_id)
        and held.get("cross_promoted_from_namespace") == source.namespace
    )


def destination_outcome(source: Any, rows_at_key: Sequence[Mapping[str, Any]]) -> Outcome:
    """What a run does with `source` given the destination's rows at its key, tombstones
    included: the namespace's own row and, of the rows other identities hold, at least a
    live one when any exists. It reads no other row. A copy a run leaves as it is
    answers for itself; a run that would write is refused while another live row holds
    the key."""
    copy = next((r for r in rows_at_key if _is_copy_of(source, r)), None)
    target = str(copy["memory_id"]) if copy is not None else ""
    if copy is not None:
        hashed = hash_is_set(source.content_sha256)
        # An unset hash on either side is not known to be the same text.
        same = hashed and str(copy["content_sha256"]) == source.content_sha256
        # A source with no hash is not known to hold another text either: its removed,
        # rejected or undecided copy is not written again on every run.
        unedited = same or not hashed
        if copy["tombstoned_at"] is not None:
            held: tuple[Status, str] | None = ("refused", "removed") if unedited else None
        elif copy["status"] == "rejected":
            held = ("refused", "rejected") if unedited else None
        elif copy["status"] == "proposed":
            held = ("noop", "pending") if unedited else None
        else:
            held = ("already_copied", "") if same else ("noop", "diverged")
        if held is not None:
            return Outcome(*held, target)
    if any(r is not copy and r["tombstoned_at"] is None for r in rows_at_key):
        return Outcome("refused", "collision", target)
    return Outcome("would_apply", "", target)
