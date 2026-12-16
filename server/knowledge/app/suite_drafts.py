"""knowledge.suites.add_draft / dismiss_drafts.

A writer that meets a failure worth keeping as a test files a draft case for the suite
that covers a memory key. It names the key, not a suite, and the answer is the draft's
id alone: a writer is an agent the suite grades, so nothing here tells it a suite's
name, a case or a count. A maintainer reads the pending drafts with
`knowledge.suites.get`, adds one by publishing a case under its id, or dismisses it.

A draft changes no served fact and is in no revision until a publish takes it. Its
state is derived on each read (`server/knowledge/store/suite_drafts.py`): a publish
that takes a draft writes no row here, and a dismissal is one more row. The drafter is
the actor of the token, never a body field.

The audit rows record ids, counts and a keyed hash (`add_draft_audit_subject`,
`dismiss_drafts_audit_subject`): the audit log is read by every reader of the namespace
and outlives an erasure, so no draft text reaches it.
"""

from __future__ import annotations

import uuid
from typing import Any

from server.auth import machines
from server.core import pg, shielded
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import NotFoundError, OverloadedError, PreconditionFailedError
from server.knowledge.api.models_suites import (
    KnowledgeSuitesAddDraftInput,
    KnowledgeSuitesAddDraftOutput,
    KnowledgeSuitesDismissDraftsInput,
    KnowledgeSuitesDismissDraftsOutput,
    SuiteCaseDraft,
)
from server.knowledge.app import suite_stores
from server.knowledge.app.suites import keyed_hash
from server.knowledge.domain import suites
from server.knowledge.store import suite_drafts as repo
from server.memory.app.provenance import writer_actor

# This migration made the table: a build below it has no erasure step for the rows, so
# neither op writes one until every live replica runs it.
DRAFTS_MIGRATION = 135  # tests/unit/test_knowledge_suite_drafts.py ties it to the file


async def _wait_for_the_fleet() -> None:
    if not await machines.fleet_at(get_client(), DRAFTS_MIGRATION):
        raise OverloadedError(
            "not every replica serves suite drafts yet; retry once the rollout is done",
            retry_after_s=30,
        )


def _as_case(case_id: str, draft: SuiteCaseDraft) -> suites.Case:
    """The draft as the case a publish would store under `case_id`."""
    case = {"case_id": case_id, **draft.model_dump()}
    return {**case, "origin": suites.stored_origin(case["origin"], "`case`")}


async def handle_knowledge_suites_add_draft(
    input: KnowledgeSuitesAddDraftInput,
) -> KnowledgeSuitesAddDraftOutput:
    """Store one draft under the suite that covers `memory_key`, when the case is one a
    publish would take and the suite's tray is not full. The answer is the id alone."""
    case_id = suites.DRAFT_PREFIX + uuid.uuid4().hex[:12]
    case = _as_case(case_id, input.case)
    suites.check_case(case, "`case`")
    await _wait_for_the_fleet()
    add = _add(input, case_id, case)
    if pg.enabled():
        # A cancelled request still runs its transaction to its commit.
        return await shielded.to_its_end(add, name="knowledge.suites.add_draft")
    return await add


async def _add(
    input: KnowledgeSuitesAddDraftInput, case_id: str, case: suites.Case
) -> KnowledgeSuitesAddDraftOutput:
    async with suite_stores.writing(input.org, input.namespace) as write:
        return await _add_in(input, case_id, case, write)


async def _add_in(
    input: KnowledgeSuitesAddDraftInput,
    case_id: str,
    case: suites.Case,
    write: suite_stores.Writing,
) -> KnowledgeSuitesAddDraftOutput:
    conn = write.conn
    with own_write_reads():  # a draft follows a publish on any replica
        heads = await suite_stores.selections(input.org, input.namespace, conn=conn)
        covered = suites.coverage(
            (h["suite"], h["memory_keys"], h["memory_key_prefixes"]) for h in heads
        )
        suite = covered.suite_for(input.memory_key)
        if suite is None:
            raise NotFoundError("no regression suite covers this key")
        counts = await suite_stores.pending_counts(input.org, input.namespace, suite, conn=conn)
        held = counts.get(suite, 0)
    if held >= suites.MAX_PENDING_DRAFTS:
        # Neither the suite's name nor its count: the limit is a documented constant.
        raise PreconditionFailedError(
            f"the suite that covers this key holds {suites.MAX_PENDING_DRAFTS} pending "
            "drafts, which is the most it takes; a maintainer adds or dismisses them"
        )
    await write.insert(
        "loom.knowledge_suite_drafts",
        [
            {
                "org": input.org,
                "namespace": input.namespace,
                "suite": suite,
                "case_id": case_id,
                "content": suites.canonical_case(case),
                "drafted_by": writer_actor(),
                "drafted_at": naive_utc_now_ms(),
            }
        ],
        repo.insert_rows,
    )
    return KnowledgeSuitesAddDraftOutput(case_id=case_id)


async def handle_knowledge_suites_dismiss_drafts(
    input: KnowledgeSuitesDismissDraftsInput,
) -> KnowledgeSuitesDismissDraftsOutput:
    """Write a dismissal for each named id that is a pending draft of the suite, and
    answer how many. An id that is unknown, dismissed or in a revision is skipped, so a
    repeat of the call dismisses nothing."""
    await _wait_for_the_fleet()
    dismiss = _dismiss(input)
    if pg.enabled():
        # A cancelled request still runs its transaction to its commit.
        return await shielded.to_its_end(dismiss, name="knowledge.suites.dismiss_drafts")
    return await dismiss


async def _dismiss(input: KnowledgeSuitesDismissDraftsInput) -> KnowledgeSuitesDismissDraftsOutput:
    async with suite_stores.writing(input.org, input.namespace) as write:
        with own_write_reads():  # a dismissal follows a draft on any replica
            ids = await suite_stores.pending_ids(
                input.org,
                input.namespace,
                input.suite,
                sorted(set(input.case_ids)),
                conn=write.conn,
            )
        if not ids:
            return KnowledgeSuitesDismissDraftsOutput(dismissed=0)
        actor, at = writer_actor(), naive_utc_now_ms()
        await write.insert(
            "loom.knowledge_suite_drafts",
            [
                {
                    "org": input.org,
                    "namespace": input.namespace,
                    "suite": input.suite,
                    "case_id": case_id,
                    "content": "",
                    "drafted_by": actor,
                    "drafted_at": at,
                }
                for case_id in ids
            ],
            repo.insert_rows,
        )
    return KnowledgeSuitesDismissDraftsOutput(dismissed=len(ids))


def add_draft_audit_subject(
    input: KnowledgeSuitesAddDraftInput, response: dict[str, Any]
) -> dict[str, Any]:
    """What a draft's audit row records, never its text: the key it is about, the id
    the server issued, the case's kind, the length and keyed hash of the case as stored,
    and how many origin runs and reports it names."""
    case_id = str(response["case_id"])
    case = _as_case(case_id, input.case)
    content = suites.canonical_case(case)
    return {
        "org": input.org,
        "namespace": input.namespace,
        "memory_key": input.memory_key,
        "case_id": case_id,
        "kind": input.case.kind,
        "chars": len(content),
        "content_hmac": keyed_hash(content),
        "origin": len(case["origin"]),
    }


def dismiss_drafts_audit_subject(
    input: KnowledgeSuitesDismissDraftsInput, response: dict[str, Any]
) -> dict[str, Any]:
    """What a dismissal's audit row records: the suite, the ids named (each of the
    shape the server issues, so none is text a person wrote) and how many of them were
    dismissed."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "suite": input.suite,
        "case_ids": sorted(set(input.case_ids)),
        "dismissed": int(response["dismissed"]),
    }
