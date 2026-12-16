"""namespace.guide_get / guide_set / guide_history.

A namespace's guide says what the namespace holds and how to use it: its key
layout, what its tags mean, which ops to call. Agents read it before their
first write and update it when they change a convention. Each edit names the
revision it was made from; of two edits made from one revision the second is
refused with the current guide, which its writer merges into and sends again.
The server never merges text itself.

A `guide_get` with `known_as_of` answers the revision that was current at that record
time (`_guide_at`): a revision is never rewritten, so the newest one written by then
is the guide of then.

A save's audit row records the revision it was made from and the text's length
and hash (`guide_audit_subject`): the audit log outlives an erasure, so the text
itself stays out of it.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from server.auth.sharing import is_personal
from server.core import instances, leases
from server.core.ch import own_write_reads, sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import OverloadedError, ValidationError
from server.identity.api.models_namespace_guide import (
    NamespaceGuideGetInput,
    NamespaceGuideGetOutput,
    NamespaceGuideHistoryInput,
    NamespaceGuideHistoryOutput,
    NamespaceGuideSetInput,
    NamespaceGuideSetOutput,
    _GuideRevision,
)
from server.identity.app import past_reads
from server.identity.app.request_scope import request_narrowed
from server.identity.store import namespace_guides as repo
from server.memory.app.provenance import writer_actor
from server.memory.app.review_routes import refuse_non_person
from server.memory.domain import review_policy

# 072_namespace_guides.sql made the table: a build below it cannot erase a guide.
_GUIDES_MIGRATION = 72  # tests/unit/test_namespace_guide.py ties it to the file


async def handle_namespace_guide_get(input: NamespaceGuideGetInput) -> NamespaceGuideGetOutput:
    """The current guide, the revision asked for, or the one current at a record time."""
    if input.known_as_of is not None:
        return await _guide_at(input, input.known_as_of)
    with own_write_reads():  # an agent reads right after another one saved, on any replica
        if input.revision:
            row = await repo.at_revision(input.org, input.namespace, input.revision)
        else:
            row = await repo.latest(input.org, input.namespace)
    return _output(row)


async def _guide_at(
    input: NamespaceGuideGetInput, known_as_of: datetime
) -> NamespaceGuideGetOutput:
    """The revision that was current at a record time, with what the answer covers. A
    revision stamped in the millisecond asked is counted. A time before the first
    revision, a namespace with none, and an erasure of the namespace that may be
    removing them answer no guide, with the block of a namespace that holds none."""
    instants = past_reads.record_instants(known_as_of, input.revision)
    k_ms = past_reads.millisecond(instants)
    # Sequential: a revision another replica just wrote is part of the answer.
    with sequential_reads():
        row = await repo.at_time(input.org, input.namespace, k_ms)
        span = await repo.span(input.org, input.namespace, k_ms)
    newest = int(span["newest"])
    # After the rows were read, and from the oldest of them: an erasure registered
    # meanwhile is seen, also when it emptied the table between the two statements.
    oldest = span["first"] if newest else row["updated_at"] if row is not None else None
    if oldest is not None and await past_reads.fenced(input.org, input.namespace, oldest):
        row, newest = None, 0
    block = past_reads.coverage(
        instants,
        input.namespace,
        "guides",
        retained_from=span["first"] if newest else None,
        same_instant=bool(newest) and int(span["same_ms"]) > 0,
    )
    if row is None:
        return NamespaceGuideGetOutput(found=False, coverage=block)
    # No revision after the time asked: the one read is the guide still. A revision
    # stamped by that time may land between the two statements, so the newest number
    # alone does not say a later one exists.
    current = span["next_after"] is None
    return _output(row).model_copy(
        update={
            "since": "current" if current else "changed",
            "superseded_at": None if current else span["next_after"],
            "coverage": block,
        }
    )


async def handle_namespace_guide_set(input: NamespaceGuideSetInput) -> NamespaceGuideSetOutput:
    """Write a new revision when `expected_revision` is the current one. The
    check and the insert run under a deployment-wide claim on the namespace's
    guide, so two replicas cannot both pass the check. A retry of a save that
    landed finds its own text current and answers without writing again."""
    if is_personal(input.namespace):
        # An end user's personal collection needs no guide, and only their user
        # erasure removes it.
        raise ValidationError("a personal collection (col-me-…) has no guide")
    await refuse_non_person(input.org, input.namespace, text=review_policy.GUIDE_REVIEW_REQUIRED)
    if not _every_replica_erases_guides():
        raise OverloadedError(
            "not every replica serves namespace guides yet; retry once the rollout is done",
            retry_after_s=30,
        )
    name = "namespace-guide:" + json.dumps([input.org, input.namespace])
    # A save is one read and one insert; the TTL is margin for a slow insert.
    async with leases.holding(name, ttl_s=30, wait_s=5.0) as held:
        if not held:
            raise OverloadedError("another edit of this guide is being saved; retry shortly")
        with own_write_reads():
            row = await repo.latest(input.org, input.namespace)
        current = int(row["revision"]) if row else 0
        summary = _stored_summary(input, row)
        if row is not None and (row["content"], row["summary"]) == (input.content, summary):
            return NamespaceGuideSetOutput(written=False, revision=current)
        if input.expected_revision != current:
            return NamespaceGuideSetOutput(
                written=False, conflict=True, revision=current, current=_output(row)
            )
        if row is None and not input.content:
            return NamespaceGuideSetOutput(written=False, revision=0)
        await repo.insert_row(
            {
                "org": input.org,
                "namespace": input.namespace,
                "revision": current + 1,
                "content": input.content,
                "summary": summary,
                "note": input.note,
                "updated_by": writer_actor(),
                "updated_at": naive_utc_now(),
            }
        )
    return NamespaceGuideSetOutput(written=True, revision=current + 1)


async def handle_namespace_guide_history(
    input: NamespaceGuideHistoryInput,
) -> NamespaceGuideHistoryOutput:
    """The newest revisions, newest first, without their text."""
    with own_write_reads():
        rows = await repo.history(input.org, input.namespace, input.limit)
    return NamespaceGuideHistoryOutput(
        revisions=[
            _GuideRevision(
                revision=int(r["revision"]),
                summary=str(r["summary"]),
                note=str(r["note"]),
                updated_by=str(r["updated_by"]),
                updated_at=r["updated_at"],
                chars=int(r["chars"]),
            )
            for r in rows
        ]
    )


async def current_guide(org: str, namespace: str) -> NamespaceGuideGetOutput:
    """The current guide as the session-start pack shows it: from any replica,
    without the sequentially consistent read a get makes."""
    return _output(await repo.latest(org, namespace))


def guide_audit_subject(input: NamespaceGuideSetInput, response: dict[str, Any]) -> dict[str, Any]:
    """What a save's audit row records, never the text, summary or note: what it
    was made from, the text's length and hash, and whether it wrote a revision."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "expected_revision": input.expected_revision,
        "chars": len(input.content),
        "content_sha256": hashlib.sha256(input.content.encode()).hexdigest(),
        "written": bool(response["written"]),
        "conflict": bool(response["conflict"]),
        "revision": int(response["revision"]),
    }


def _every_replica_erases_guides() -> bool:
    """Whether every live replica runs a build with loom.namespace_guides
    (`instances.every_live_replica_at`)."""
    return instances.every_live_replica_at(_GUIDES_MIGRATION)


def _stored_summary(input: NamespaceGuideSetInput, row: dict[str, Any] | None) -> str:
    """The summary the save stores: none for a cleared guide, the current one
    when the save leaves it out, and otherwise the one sent, on one line."""
    if not input.content:
        return ""
    if input.summary is None:
        return str(row["summary"]) if row else ""
    return " ".join(input.summary.split())


def _output(row: dict[str, Any] | None) -> NamespaceGuideGetOutput:
    # A token narrowed to one user reads the guide (guide_get, the session-start
    # pack) but not who wrote it.
    if row is None:
        return NamespaceGuideGetOutput(found=False)
    return NamespaceGuideGetOutput(
        found=bool(row["content"]),
        revision=int(row["revision"]),
        content=str(row["content"]),
        summary=str(row["summary"]),
        note=str(row["note"]),
        updated_by="" if request_narrowed() else str(row["updated_by"]),
        updated_at=row["updated_at"],
    )
