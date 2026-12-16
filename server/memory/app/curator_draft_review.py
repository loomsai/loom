"""An administrator's review of a curator's draft: who may accept or rewrite it, the hash
that names the text decided on, and the fact an acceptance or a rewrite writes."""

from __future__ import annotations

import json
import uuid
from typing import Any

import server.memory.store as memory_repo
from server.core.errors import (
    AuthInsufficientError,
    ChecksRequiredError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.identity.app.reviewers import NotAReviewer, reviewer_subjects
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.domain import citation_pointer
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.api.models_learnings import LearningsReviewInput, ListedDecision
from server.memory.app.provenance import deciding_actor
from server.memory.domain import curator
from server.memory.domain.definitions import CURATOR_DRAFT_KIND, CURATOR_DRAFT_MIGRATION
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.grounding import CITED
from server.tasks.domain.session_runs import PASS_AGENT

# The `source_trace` of the fact an accepted draft becomes, before its candidate id.
TRACE = "curator:"
# The refusal codes a draft's write can meet, each raised before `memory.set` inserts a row.
_REFUSED_BEFORE_INSERT = frozenset(
    {"PRECONDITION_FAILED", "PINNED_CONFLICT", "BLACKLISTED", "LOCKED"}
)


async def fleet_ready() -> bool:
    """Whether every live replica keeps a draft from everyone but the namespace's
    administrators: it has the migration that adds the draft's evidence. A fleet that
    cannot be read is not ready (`fleet_at`)."""
    from server.auth.machines import fleet_at
    from server.core.ch import get_client

    return await fleet_at(get_client(), CURATOR_DRAFT_MIGRATION)


async def require_fleet() -> None:
    """An older build lists a draft to every reader of the namespace, so no draft is
    reviewed while one may serve."""
    if not await fleet_ready():
        raise OverloadedError(
            "not every replica keeps a curator's draft private; retry after the rollout",
            retry_after_s=30,
        )


def value(row: dict[str, Any]) -> Any:
    """The draft's text, decoded; None for a blanked draft."""
    raw = row.get("proposed_value")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


def content_sha256(row: dict[str, Any]) -> str:
    """The hash `learnings.list` serves for a draft and `approved_sha256` echoes."""
    return served_content_sha256(value(row))


def pointer(row: dict[str, Any]) -> dict[str, Any] | None:
    """The draft's stored evidence pointer; None when the row holds no JSON object."""
    try:
        parsed = json.loads(row.get("evidence") or "")
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def report_of(row: dict[str, Any]) -> str:
    """The id of the problem report a curator's draft answers, as its candidate stores
    it; '' for a draft that answers a repeated question and for any other candidate. No
    report is read: the id stands when the report is closed or gone."""
    if row.get("source_kind") != CURATOR_DRAFT_KIND:
        return ""
    return curator.report_of(str(row.get("source_resource_id") or ""))


# The state each decision leaves a draft in.
_DECIDED = {"promote": "promoted", "reject": "rejected", "rewrite": "rewritten"}


def state(row: dict[str, Any]) -> str:
    """What a draft's row says of it: its status, or `rewritten` for a `rejected` row
    whose reason names the fact a rewrite left (`curator.rewritten_fact`)."""
    status = str(row["status"])
    reason = str(row.get("decision_reason") or "")
    return "rewritten" if curator.rewritten_fact(status, reason) else status


def decided(row: dict[str, Any]) -> tuple[ListedDecision, str]:
    """The `decision` and `memory_id` `learnings.list` serves for a candidate: neither
    while it is pending, `rewritten` and the fact's id for a rewritten draft, else its
    status. Only a `curator_draft` reads as rewritten."""
    status = row["status"]
    if status == "pending":
        return "", ""
    if row.get("source_kind") != CURATOR_DRAFT_KIND:
        return status, ""
    fact_id = curator.rewritten_fact(status, str(row.get("decision_reason") or ""))
    return ("rewritten", fact_id) if fact_id else (status, "")


def refuse_other_decision(input: LearningsReviewInput, row: dict[str, Any]) -> None:
    """A draft is decided once: its `rejected` or `promoted` row is what keeps the
    question from being drafted again, and the fact of a promotion or a rewrite is
    already served."""
    held = state(row)
    if held not in ("pending", _DECIDED[input.decision]):
        raise PreconditionFailedError(f"this draft is already {held}")


async def require_acceptance(input: LearningsReviewInput, row: dict[str, Any]) -> None:
    """Refuse a promotion or a rewrite unless a person who administers the namespace
    decides, under their own name, on the text `learnings.list` served them (on a
    single-user server only this machine reaches, the one user,
    `reviewers.reviewer_subjects`). Writes nothing."""
    if (input.destination or "memory") != "memory":
        raise ValidationError("a curator draft is promoted only to memory")
    try:
        await reviewer_subjects(input.org, input.namespace, deciding_actor())
    except NotAReviewer as e:
        raise AuthInsufficientError("A human administrator must review the draft.") from e
    if not input.approved_sha256 or input.approved_sha256 != content_sha256(row):
        # Without the stored hash: the reviewer reads the draft again and approves the
        # text it holds, never a hash whose text they have not seen.
        raise PreconditionFailedError(
            "`approved_sha256` is not the hash of this draft; list it again and approve "
            "what it holds"
        )
    if not str((pointer(row) or {}).get("key") or ""):
        raise ValidationError("this draft cites no document, so there is nothing to accept")


def require_rewrite(input: LearningsReviewInput, row: dict[str, Any]) -> None:
    """Refuse a rewrite with no text, with a reason of the caller's (the stored reason
    names the fact) or with the draft's own text, which would store an acceptance as
    the reviewer's own statement. Writes nothing."""
    if not input.value.strip():
        raise ValidationError("a rewrite needs `value`, the text of the fact")
    if input.reason:
        raise ValidationError("a rewrite takes no `reason`")
    if served_content_sha256(input.value) == content_sha256(row):
        raise ValidationError(
            "this is the draft's own text; accept the draft", reason="same_as_draft"
        )


def reference(namespace: str, cited: dict[str, Any]) -> dict[str, Any]:
    """The reference a fact keeps of the document its draft's pointer `cited` names: the
    pointer's fields of a reference, with the candidate's `namespace` and nothing
    missed where the pointer says neither. The pointer's `run_id` stays on the
    candidate."""
    kept = {field: cited.get(field) for field in ("kind", "key", "version", "sha256", "recheck")}
    kept["namespace"] = cited.get("namespace") or namespace
    kept["missed"] = cited.get("missed") or 0
    if cited.get("doc_sha256"):
        kept["doc_sha256"] = cited["doc_sha256"]
    return kept


def fact(org: str, namespace: str, row: dict[str, Any]) -> MemorySetInput:
    """The write that makes an accepted draft a fact: the curator's namespace-wide row
    under the draft's key, written only where no row is, graded `cited` with the
    reference to the document the draft cites. The row's `actor` is the reviewer: the
    review's token, else the single user deciding from the HTTP op transport
    (`provenance.deciding_actor`)."""
    return _fact(org, namespace, row, value(row), "derived")


def rewrite_fact(org: str, namespace: str, row: dict[str, Any], text: str) -> MemorySetInput:
    """The write that stores a reviewer's own `text` in place of a draft: `fact()` with
    that text and no declared class, so the row is `asserted` as any statement of its
    writer. The identity, key, trace and citation are the accepted draft's, so one draft
    leaves at most one fact."""
    return _fact(org, namespace, row, text, None)


def _fact(
    org: str, namespace: str, row: dict[str, Any], text: Any, source_class: str | None
) -> MemorySetInput:
    cited = pointer(row) or {}
    write = MemorySetInput(
        org=org,
        namespace=namespace,
        agent=PASS_AGENT,
        memory_key=row["memory_key"],
        memory_type="semantic",
        value=text,
        source_class=source_class,
        source_trace=f"{TRACE}{row['candidate_id']}",
        source_resource_id=str(cited.get("key") or ""),
        if_match_sha256="absent",
    )
    write._grounding = CITED
    write._evidence = citation_pointer.wrap([reference(namespace, cited)])
    return write


async def head(write: MemorySetInput) -> Any:
    """The live row under the draft's key and the curator's identity, read from a
    replica that has every write; None where the key holds none."""
    return await memory_repo.get_by_key(
        memory_repo.Identity(org=write.org, namespace=write.namespace, agent=write.agent),
        write.memory_key,
        scope=WHOLE_NAMESPACE,
        fresh=True,
        strong=True,
        include_expired=False,
    )


async def written(write: MemorySetInput) -> bool:
    """Whether a promotion of this draft already wrote its fact: a review that stopped
    between the write and its decision row completes on a repeat without a second
    write, which the `absent` precondition would refuse."""
    row = await head(write)
    return (
        row is not None
        and row.source_trace == write.source_trace
        and served_content_sha256(row.value) == served_content_sha256(write.value)
    )


def left_by_review(write: MemorySetInput, row: dict[str, Any], held: Any) -> str:
    """The id of the fact an earlier review of this pending draft left under its key,
    which a rewrite closes the draft on with no second write: `held`, the key's live
    row, when it carries the draft's trace. '' where the key is free or holds any other
    row, which the write's `absent` precondition judges. A row with the draft's own
    text is an acceptance's, and a rewrite is refused over it."""
    if held is None or held.source_trace != write.source_trace:
        return ""
    if served_content_sha256(held.value) == content_sha256(row):
        raise PreconditionFailedError(
            "an acceptance already wrote this draft's fact; send `promote` to close it"
        )
    return str(held.memory_id)


def require_same_rewrite(fact_id: str, text: str, held: Any) -> None:
    """Refuse a repeated rewrite of a rewritten draft unless `held`, the key's live row,
    is the fact `fact_id` the draft's record names and still holds `text`."""
    if (
        held is None
        or str(held.memory_id) != fact_id
        or served_content_sha256(held.value) != served_content_sha256(text)
    ):
        raise PreconditionFailedError("this draft is already rewritten")


def require_stored(answer: MemorySetOutput) -> None:
    """Refuse a promotion or a rewrite whose write stored no row under the draft's key:
    `memory.set` merges a text a row of the namespace already states and inserts
    nothing, so no row would carry the reviewer, the draft's trace or its pointer."""
    if not answer.noop:
        return
    held = f" ({answer.merged_into_key!r})" if answer.merged_into_key else ""
    raise PreconditionFailedError(
        f"a row of this namespace{held} already states this text, so no fact "
        "was written; reject the draft"
    )


def outcome_known(refusal: Exception) -> bool:
    """Whether a refused promotion left no insert on its way. `memory.set` raises its
    refusal codes before its insert and checks a text against the namespace's deletions
    before each insert it sends, a required regression suite refuses at the commit
    before any insert, and `require_stored` raises after the write's answer.
    Any other failure leaves the write's outcome unknown."""
    if isinstance(refusal, PreconditionFailedError | ChecksRequiredError):
        return True
    if isinstance(refusal, ValidationError):
        return refusal.extra.get("reason") == "forgotten"
    detail = getattr(refusal, "detail", None)
    return isinstance(detail, dict) and detail.get("code") in _REFUSED_BEFORE_INSERT


def candidate_of(agent: str, source_trace: str) -> str:
    """The candidate id the row of an accepted draft names; '' for any other row, one
    whose trace a caller wrote with no id in it included."""
    trace = trace_body(source_trace)
    if agent != PASS_AGENT or not trace.startswith(TRACE):
        return ""
    try:
        return str(uuid.UUID(trace.removeprefix(TRACE)))
    except ValueError:
        return ""
